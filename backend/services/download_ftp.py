"""FTP/FTPS transfer engine for Downloads (ethos-nas#168).

Sibling of `download_transfer.py` (HTTP): the same part-file contract
(`<dest>.part` + atomic finalize), token-bucket rate limiting, pause/cancel
through a stop event and bounded retries with REST resume — but over an FTP
control/data connection pair built on stdlib `ftplib` (no new core dependency).

Security invariants:

* The router resolves the URL host and rejects private/loopback targets for
  non-admins before the task is created (`_reject_private_url`) — the same
  guard HTTP uses.
* The data channel can never be bounced to another address: every client here
  keeps ``trust_server_pasv_ipv4_address = False`` (the ftplib default on
  Python 3.13+), so PASV/EPSV advertised addresses are ignored and the data
  connection always goes to the control-connection peer — the IP that was
  already guarded at task-creation time.

Anonymous access only: `download_urls.validate_url` rejects ftp URLs with
embedded credentials, so no secret ever reaches the task store or `_public`.
"""

import ftplib
import logging
import socket
import threading
import urllib.parse

from backend.services.download_transfer import (
    CHUNK_SIZE,
    GLOBAL_LIMITER,
    MAX_TRANSFER_RETRIES,
    RETRY_BACKOFF_CAP,
    RETRYABLE_NET_ERRORS,
    RateLimiter,
    finalize_part,
    part_path,
)

logger = logging.getLogger("ethos-nas.services.download_ftp")

FTP_TIMEOUT = 60.0
#: Port for implicit FTPS (TLS starts immediately, no AUTH TLS command).
IMPLICIT_TLS_PORT = 990

FTP_RETRYABLE_ERRORS = RETRYABLE_NET_ERRORS + (ftplib.error_temp,)


class _StopTransfer(Exception):
    """Raised inside the RETR callback when pause/cancel was requested."""


class _NoPasvTrust:
    """Mixin: never trust a PASV/EPSV-advertised address.

    ``trust_server_pasv_ipv4_address`` stays False (also the ftplib default on
    Python 3.13+): ``makepasv``/EPSV then return the control-connection peer
    IP, so a malicious server cannot redirect the data channel to an internal
    address (FTP bounce / SSRF). Set explicitly so a future ftplib default
    change cannot silently reopen that hole.
    """

    trust_server_pasv_ipv4_address = False


class GuardedFTP(_NoPasvTrust, ftplib.FTP):
    """Plain FTP client with the PASV-trust invariant pinned."""


class ExplicitFTPS(_NoPasvTrust, ftplib.FTP_TLS):
    """FTPS on an explicit port: ``login()`` issues AUTH TLS automatically."""


class ImplicitFTPS(_NoPasvTrust, ftplib.FTP_TLS):
    """FTPS where TLS starts immediately (port 990, no AUTH TLS command)."""

    def connect(self, host="", port=0, timeout=-999, source_address=None):
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        self.sock = socket.create_connection((self.host, self.port), self.timeout, source_address=source_address)
        self.af = self.sock.family
        # Wrap before the first read: an implicit-TLS server sends nothing
        # until the handshake completes.
        self.sock = self.context.wrap_socket(self.sock, server_hostname=self.host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome


def parse_ftp_url(url: str) -> dict:
    """Split an ftp(s):// URL into connection parameters.

    ``ftps`` without an explicit port means implicit TLS on 990; any explicit
    port uses explicit AUTH TLS on that port. Raises ``ValueError`` for other
    schemes, a missing host or an invalid port.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("ftp", "ftps"):
        raise ValueError(f"Unsupported FTP scheme: {scheme or '(none)'}")
    host = parsed.hostname or ""
    if not host:
        raise ValueError("FTP URL must include a host")
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in FTP URL: {exc}") from exc
    if raw_port is not None and not 1 <= raw_port <= 65535:
        raise ValueError("Invalid port in FTP URL")
    port = raw_port or (IMPLICIT_TLS_PORT if scheme == "ftps" else 21)
    path = urllib.parse.unquote(parsed.path or "/") or "/"
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "path": path,
        "implicit_tls": scheme == "ftps" and port == IMPLICIT_TLS_PORT,
    }


def _quote(path: str) -> str:
    """Quote a remote path for SIZE/RETR when it contains spaces."""
    if any(ch in path for ch in (" ", "\t")):
        return '"' + path.replace('"', "") + '"'
    return path


def _connect(spec: dict) -> ftplib.FTP:
    if spec["implicit_tls"]:
        ftp = ImplicitFTPS(timeout=FTP_TIMEOUT)
    elif spec["scheme"] == "ftps":
        ftp = ExplicitFTPS(timeout=FTP_TIMEOUT)
    else:
        ftp = GuardedFTP(timeout=FTP_TIMEOUT)
    ftp.connect(spec["host"], spec["port"], timeout=FTP_TIMEOUT)
    return ftp


def _remote_size(ftp: ftplib.FTP, path: str) -> int:
    """SIZE for `path`; 0 when the server does not support it (stream to EOF)."""
    try:
        return max(int(ftp.size(_quote(path)) or 0), 0)
    except (ftplib.Error, ValueError, TypeError):
        # ftplib.Error is the base of error_perm/error_temp — a missing SIZE
        # (550) or an unsupported command simply means "size unknown".
        return 0


def stream_from_ftp(
    url: str,
    state: dict,
    resume_from: int,
    stop_event: threading.Event,
    on_chunk=None,
    on_open=None,
    limit_bps: int = 0,
    global_bps: int = 0,
    on_retry=None,
) -> int:
    """Stream an ftp(s):// URL into ``state["dest"]`` — the FTP twin of
    `download_transfer.stream_to_file` (same callbacks, same .part contract).

    `on_open(status, content_length, headers, start_pos)` mirrors the HTTP
    engine: 206 + remaining bytes when resuming, 200 + SIZE otherwise (0 when
    the server has no SIZE — the transfer then runs to EOF). Returns the final
    file size in bytes; a pre-set `stop_event` returns early keeping the
    `.part` for a later resume.
    """
    spec = parse_ftp_url(url)
    remote = _quote(spec["path"])
    pos = max(0, int(resume_from or 0))
    own_limiter = RateLimiter()
    retries = 0
    while True:
        if stop_event.is_set():
            return pos
        ftp = None
        try:
            ftp = _connect(spec)
            ftp.login("anonymous", "ethos-nas@localhost")
            if isinstance(ftp, ftplib.FTP_TLS):
                # Protect the data channel too (PROT P); for implicit TLS the
                # control socket is already wrapped by ImplicitFTPS.connect.
                ftp.prot_p()
            ftp.voidcmd("TYPE I")
            size = _remote_size(ftp, spec["path"])
            if on_open is not None:
                if pos > 0:
                    on_open(206, max(size - pos, 0), {}, pos)
                else:
                    on_open(200, size, {}, 0)
            part = part_path(state["dest"])

            def _writer(out):
                def _write(data: bytes) -> None:
                    nonlocal pos
                    if stop_event.is_set():
                        raise _StopTransfer()
                    out.write(data)
                    pos += len(data)
                    if on_chunk is not None:
                        on_chunk(pos)
                    # Effective bandwidth limits: per-task plus the shared global cap.
                    own_limiter.consume(len(data), limit_bps, stop_event)
                    GLOBAL_LIMITER.consume(len(data), global_bps, stop_event)

                return _write

            while True:
                mode = "ab" if pos > 0 else "wb"
                rest = pos if pos > 0 else None
                try:
                    with open(part, mode) as out:
                        ftp.retrbinary(f"RETR {remote}", _writer(out), blocksize=CHUNK_SIZE, rest=rest)
                    break  # clean EOF — the transfer is complete
                except ftplib.error_perm as exc:
                    if rest is None:
                        raise RuntimeError(f"FTP RETR failed for {spec['path']}: {exc}") from exc
                    # The server refused REST (or the partial is stale): rewrite
                    # from scratch instead of failing the whole task.
                    logger.warning("FTP resume of %s refused (%s) — restarting from byte 0", url, exc)
                    pos = 0
                except _StopTransfer:
                    return pos  # paused/canceled — keep the .part for a later resume
            finalize_part(state["dest"])
            return pos
        except FTP_RETRYABLE_ERRORS as exc:
            retries += 1
            if retries > MAX_TRANSFER_RETRIES:
                logger.error("FTP transfer of %s failed after %d retries: %s", url, retries - 1, exc)
                raise RuntimeError(f"FTP download failed: {exc}") from exc
            if on_retry is not None:
                try:
                    on_retry(retries, MAX_TRANSFER_RETRIES, exc)
                except Exception:  # noqa: BLE001 — a broken observer must not kill the transfer
                    logger.warning("on_retry callback failed for %s", url, exc_info=True)
            logger.warning(
                "FTP transfer of %s stalled at %d bytes (%s) — retry %d/%d",
                url,
                pos,
                exc,
                retries,
                MAX_TRANSFER_RETRIES,
            )
            # Wait (not sleep) so pause/cancel takes effect during the backoff.
            if stop_event.wait(min(RETRY_BACKOFF_CAP, 2.0 * (2 ** (retries - 1)))):
                return pos
        finally:
            if ftp is not None:
                try:
                    ftp.quit()
                except Exception:  # noqa: BLE001 — teardown must never mask the result
                    try:
                        ftp.close()
                    except Exception:  # noqa: BLE001
                        pass
