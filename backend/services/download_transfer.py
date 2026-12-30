"""HTTP transfer engine for Downloads.

Extracted from `backend/routers/downloads.py` (TODO.md P2-01): part-file
handling, the token-bucket bandwidth limiter, the disk-space guard and the
range-resuming streamer. Everything here is blocking and runs inside the
router's worker threads; no router state is read.
"""

import http.client
import logging
import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from backend.services import download_urls

logger = logging.getLogger("ethos-nas.services.download_transfer")

MIN_FREE_BYTES = 256 * 1024 * 1024
# Bounds for the in-transfer filesystem check.
_MIN_RUNTIME_FREE_BYTES = 64 * 1024 * 1024
_DISK_CHECK_INTERVAL = 30.0
CHUNK_SIZE = 65536

# Transient network errors worth retrying with a Range resume. socket.timeout
# (an alias of TimeoutError since 3.10) is what "The read operation timed out"
# is; ConnectionError covers resets/broken pipes; HTTPException covers a
# malformed response mid-stream; URLError wraps connection-phase failures.
RETRYABLE_NET_ERRORS = (TimeoutError, ConnectionError, http.client.HTTPException, urllib.error.URLError)
MAX_TRANSFER_RETRIES = 10  # per file, before the task is marked failed
RETRY_BACKOFF_CAP = 30.0  # seconds
# Fast-fail (ethos-nas#512): a host that refuses connections / does not resolve
# at zero bytes will not come back within the retry window — after this many
# consecutive connection-phase failures the task fails immediately instead of
# burning ~3.5 min of backoff per task-level re-queue. Mid-download stalls keep
# the full MAX_TRANSFER_RETRIES budget (the server was reachable a moment ago).
FAST_FAIL_CONNECT_FAILURES = 3
# Redirect-chain cap (ethos-nas#167): applies to every transfer, admins included.
MAX_REDIRECTS = 10


def _is_connect_failure(exc: BaseException) -> bool:
    """True for connection-phase failures: refused host or unresolvable name.

    ``urllib.error.URLError`` wraps the underlying ``ConnectionRefusedError`` /
    ``socket.gaierror`` (DNS NXDOMAIN) in its ``reason``; both mean the peer was
    never reached, so no byte of this attempt can succeed.
    """
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


class RedirectBlockedError(RuntimeError):
    """A redirect hop was refused — private target, unresolvable host or hop cap.

    Deliberately NOT in RETRYABLE_NET_ERRORS: a blocked hop must fail the task
    immediately instead of retrying into the same guard (SSRF protection).
    """


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-checks every redirect hop before the connection is made (#167).

    The initial URL passes ``_reject_private_url`` at task-creation time, but a
    public host can 302 to ``127.0.0.1`` / RFC1918 / cloud-metadata addresses —
    without this guard the NAS becomes an internal-network proxy. Each hop is
    resolved and checked with ``download_urls.is_blocked_ip``; ``allow_private``
    (captured from the task creator's role — workers run in system scope) lets
    admins point downloads at LAN sources, matching the add-time guard.
    """

    def __init__(self, allow_private: bool = False):
        super().__init__()
        self._allow_private = allow_private
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.hops >= MAX_REDIRECTS:
            raise RedirectBlockedError("too many redirects")
        self.hops += 1
        if not self._allow_private:
            host = urllib.parse.urlparse(newurl).hostname or ""
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError as exc:
                raise RedirectBlockedError(f"cannot resolve redirect host: {exc}") from exc
            for info in infos:
                if download_urls.is_blocked_ip(str(info[4][0])):
                    raise RedirectBlockedError("private, loopback or link-local address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def part_path(dest: str) -> str:
    return dest + ".part"


def finalize_part(dest: str) -> None:
    """Atomically move `<dest>.part` to its final name."""
    part = part_path(dest)
    if not os.path.exists(part):
        return
    try:
        os.replace(part, dest)
    except OSError as exc:
        logger.warning("Could not finalize %s: %s", dest, exc)


def resume_source(dest: str) -> int:
    """Bytes resumable for `dest`.

    New transfers write `<dest>.part`; older versions wrote the final name
    directly, so a legacy partial is renamed once and resumed from there.
    """
    part = part_path(dest)
    if not os.path.exists(part) and os.path.exists(dest):
        try:
            os.replace(dest, part)
        except OSError as exc:
            logger.warning("Could not adopt legacy partial %s: %s", dest, exc)
    return os.path.getsize(part) if os.path.exists(part) else 0


# ── Torrent-body validation (#603) ──────────────────────────────────────────
# A URL pasted into Download Manager that answers with HTML (a login page,
# an error interstitial) used to finish as a silent "completed" when the task
# name or Content-Type signalled a .torrent. The worker calls these two helpers
# after streaming: `looks_like_torrent` decides whether the body must be valid
# bencode, `validate_torrent_body` says why it is not.

_TORRENT_VALIDATION_MAX_BYTES = 64 * 1024 * 1024


def looks_like_torrent(content_type: str, content_disposition: str, name: str) -> bool:
    """True when the response headers or the task name signal a .torrent file.

    Any of the three signals is enough: an ``application/x-bittorrent``
    Content-Type, a Content-Disposition naming a ``*.torrent`` file, or a task
    name ending in ``.torrent``.
    """
    if "application/x-bittorrent" in (content_type or "").lower():
        return True
    if ".torrent" in (content_disposition or "").lower():
        return True
    return str(name or "").lower().endswith(".torrent")


def validate_torrent_body(path: str) -> str | None:
    """Check that a downloaded file is a real bencode torrent (#603).

    Returns ``None`` when the bytes parse as a .torrent, otherwise a short,
    user-readable reason. The realistic failure is a login/error page served
    with a 200 instead of the file; a body that does not even start with the
    bencode dictionary marker ``d`` is rejected without parsing. Files larger
    than the cap cannot be torrent metadata and are rejected up front.

    I/O is limited to the first N bytes plus a minimal parse buffer to avoid
    reading huge fake torrents.
    """
    _TORRENT_PARSE_LIMIT = 4 * 1024 * 1024  # read at most 4 MiB for validation
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return f"cannot read the downloaded file for validation ({exc})"
    if size == 0:
        return "the server returned an empty body — no .torrent file was delivered"
    if size > _TORRENT_VALIDATION_MAX_BYTES:
        return ("the downloaded file is too large to be a .torrent "
                f"({size} bytes) — the server did not deliver torrent metadata")
    try:
        with open(path, "rb") as fh:
            # Read the first few KiB to check the bencode marker without loading the whole file.
            first_chunk = fh.read(8192)
            if not first_chunk:
                return "cannot read the downloaded file for validation (empty read)"
            data = bytearray(first_chunk)
            # Quick marker check – works on the first chunk only.
            if bytes(data).lstrip()[:1] != b"d":
                snippet = bytes(data)[:80].decode("utf-8", "replace").strip().replace("\n", " ")
                return ("the server returned HTML instead of a .torrent file — the site "
                        f'probably requires login (body starts with "{snippet}")')
            # Incrementally feed the parser until it succeeds or we hit the parse limit.
            # This keeps I/O bounded for huge fake files while preserving validation accuracy.
            from backend.services.bencode import parse_torrent
            chunk_size = 64 * 1024
            max_read = min(size, _TORRENT_PARSE_LIMIT)
            # Already consumed 8192 bytes; continue from current file offset.
            while len(data) < max_read:
                try:
                    parse_torrent(bytes(data))
                    return None
                except ValueError as exc:
                    msg = str(exc).lower()
                    if "truncated" in msg or "unexpected end" in msg:
                        # Need more bytes to finish parsing – read next chunk.
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        data.extend(chunk)
                        continue
                    # Real bencode error – do not read further.
                    return f"the downloaded file is not a valid .torrent ({exc})"
                except Exception:
                    # Parser rejected the bytes – not a torrent.
                    return "the downloaded file is not a valid .torrent (the parser rejected it)"
            # Final attempt with the data we have (up to the parse limit).
            try:
                parse_torrent(bytes(data))
                return None
            except ValueError as exc:
                return f"the downloaded file is not a valid .torrent ({exc})"
            except Exception:
                return "the downloaded file is not a valid .torrent (the parser rejected it)"
    except OSError as exc:
        return f"cannot read the downloaded file for validation ({exc})"

class RateLimiter:
    """Token-bucket style minimum spacing between chunk writes (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_at = 0.0

    def consume(self, nbytes: int, bps: int, stop: threading.Event) -> None:
        if bps <= 0 or nbytes <= 0:
            return
        with self._lock:
            now = time.time()
            start = max(now, self._next_at)
            self._next_at = start + nbytes / bps
            wait = self._next_at - now
        if wait > 0 and stop.wait(wait):
            return


GLOBAL_LIMITER = RateLimiter()

# Per-package limiters: every part of one package consumes from the same bucket,
# so a "package speed limit" caps the group instead of each connection.
_SHARED_LIMITERS: dict[str, RateLimiter] = {}
_SHARED_LOCK = threading.Lock()


def shared_limiter(key: str) -> RateLimiter:
    """The process-wide limiter for `key` (one bucket per package)."""
    with _SHARED_LOCK:
        limiter = _SHARED_LIMITERS.get(key)
        if limiter is None:
            limiter = _SHARED_LIMITERS[key] = RateLimiter()
        return limiter


def forget_shared_limiter(key: str) -> None:
    """Drop a package bucket (limit removed); a running part keeps its old one."""
    with _SHARED_LOCK:
        _SHARED_LIMITERS.pop(key, None)


def check_disk_space(task: dict, cfg: dict) -> str:
    """Return a human error when the task's target filesystem is too full."""
    raw = str(task.get("path") or "").strip()
    target = raw if raw and os.path.isdir(raw) else os.path.dirname(raw)
    if not target or not os.path.isdir(target):
        target = str(cfg.get("download_dir") or "")
    try:
        free = shutil.disk_usage(target).free
    except OSError:
        return ""  # unknown filesystem — let the write itself report the error
    need = int(task.get("size") or 0)
    if need and free < need + MIN_FREE_BYTES:
        return f"Not enough disk space: need {need / 1e9:.1f} GB, {free / 1e9:.1f} GB free in {target}"
    if free < MIN_FREE_BYTES:
        return f"Not enough disk space: only {free / 1e6:.0f} MB free in {target}"
    return ""


def stream_to_file(
    url: str,
    state: dict,
    resume_from: int,
    stop_event: threading.Event,
    on_chunk=None,
    on_open=None,
    limit_bps: int = 0,
    global_bps: int = 0,
    limit_key: str = "",
    headers: dict | None = None,
    allow_private_redirects: bool = False,
    on_retry=None,
) -> int:
    """Stream `url` into `state["dest"]`, resuming from `resume_from` bytes on disk.

    `state` is a mutable dict holding at least {"dest": str}; callers may change
    state["dest"] from on_open() and the file follows the new path.

    Transient network errors (read timeouts, resets, dropped connections) are
    retried by reopening the connection with an HTTP Range header — a stalled
    multi-GB transfer no longer kills the whole task. Permanent errors (HTTP
    4xx/5xx) propagate immediately.

    on_open(status, content_length, headers, start_pos) is called before the
    file is opened for each attempt; on_chunk(pos) after every chunk written
    (pos = new absolute file position); on_retry(attempt, max_attempts, exc)
    after every retryable failure, before the backoff wait (ethos-nas#512 —
    lets the router record the attempt in the task record). Returns the final
    file size in bytes.

    `headers` carries optional request metadata (Referer, Cookie,
    Authorization, User-Agent) — user-supplied per-task headers (#167) or
    provider-resolved ones for multihoster links; they never replace the
    Range header the engine owns. Every redirect hop is re-checked against the
    private-network guard (#167); `allow_private_redirects` (the task creator's
    admin flag, captured at creation time) exempts LAN sources.
    """
    pos = max(0, int(resume_from or 0))
    retries = 0
    connect_fails = 0  # consecutive connection-phase failures at zero bytes (#512)
    last_disk_check = 0.0
    extra_headers = {str(k): str(v) for k, v in (headers or {}).items() if v}
    # A package limit is shared by every part; a per-task limit spaces only this file.
    own_limiter = shared_limiter(limit_key) if limit_key else RateLimiter()
    opener = urllib.request.build_opener(_GuardedRedirectHandler(allow_private_redirects))
    while True:
        if stop_event.is_set():
            return pos
        request_headers = {"User-Agent": "EthOS-NAS-DownloadStation/2.0", "Accept": "*/*", **extra_headers}
        if pos > 0:
            request_headers["Range"] = f"bytes={pos}-"
        try:
            req = urllib.request.Request(url, headers=request_headers)
            # Guarded opener: every redirect hop re-runs the SSRF check (#167).
            with opener.open(req, timeout=60) as resp:  # nosec B310 — scheme checked by caller
                # Track final URL after redirects for login-page detection (#799)
                try:
                    final_url = resp.geturl()
                except Exception:
                    final_url = url
                state.setdefault("_final_url", final_url)
                status = getattr(resp, "status", 200)
                start_pos = pos
                if pos > 0 and status == 200:
                    pos = 0  # server ignored Range → restart from zero
                    start_pos = 0
                content_length = int(resp.headers.get("Content-Length") or 0)
                if on_open is not None:
                    on_open(status, content_length, resp.headers, start_pos)
                mode = "ab" if (start_pos > 0 and status == 206) else "wb"
                expected_total = (start_pos + content_length) if content_length > 0 else 0
                # Write to `<dest>.part` and rename on success, so a growing
                # download is never mistaken for a complete file by Gallery,
                # the file indexer or Radarr/Sonarr.
                part = part_path(state["dest"])
                with open(part, mode) as out:
                    while True:
                        if stop_event.is_set():
                            return pos
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        pos += len(chunk)
                        if on_chunk is not None:
                            on_chunk(pos)
                        # Effective bandwidth limits: per-task plus the shared global cap.
                        own_limiter.consume(len(chunk), limit_bps, stop_event)
                        GLOBAL_LIMITER.consume(len(chunk), global_bps, stop_event)
                        # A full disk must fail the task instead of silently
                        # filling the root filesystem. Checked every 30 s.
                        now = time.time()
                        if now - last_disk_check >= _DISK_CHECK_INTERVAL:
                            last_disk_check = now
                            try:
                                free = shutil.disk_usage(os.path.dirname(state["dest"]) or ".").free
                            except OSError:
                                free = None
                            if free is not None and free < _MIN_RUNTIME_FREE_BYTES:
                                raise RuntimeError("Not enough disk space to continue the download")
                # A clean EOF before the advertised length means the server
                # dropped the connection — retry with Range, don't call it done.
                if expected_total > 0 and pos < expected_total:
                    raise ConnectionError(
                        f"connection dropped after {pos - start_pos} of {expected_total - start_pos} bytes"
                    )
            finalize_part(state["dest"])
            return pos  # clean EOF at the expected length
        except urllib.error.HTTPError as e:
            if e.code == 416 and pos > 0:
                # Range beyond EOF — the file is already complete on disk.
                finalize_part(state["dest"])
                return pos
            raise  # permanent server-side error — retrying won't help
        except RETRYABLE_NET_ERRORS as exc:
            retries += 1
            # Fast-fail (#512): a dead host (connection refused / DNS failure)
            # at zero bytes cannot recover inside the backoff window — fail now
            # instead of burning the full retry budget on every re-queue.
            if pos == 0 and _is_connect_failure(exc):
                connect_fails += 1
            else:
                connect_fails = 0
            if retries > MAX_TRANSFER_RETRIES:
                raise
            if connect_fails >= FAST_FAIL_CONNECT_FAILURES:
                logger.error(
                    "Transfer of %s: host unreachable at 0 bytes (%s) — giving up after %d connect failures",
                    url,
                    exc,
                    connect_fails,
                )
                raise
            if on_retry is not None:
                try:
                    on_retry(retries, MAX_TRANSFER_RETRIES, exc)
                except Exception:  # noqa: BLE001 — a broken observer must not kill the transfer
                    logger.warning("on_retry callback failed for %s", url, exc_info=True)
            logger.warning(
                "Transfer of %s stalled at %d bytes (%s) — retry %d/%d", url, pos, exc, retries, MAX_TRANSFER_RETRIES
            )
            # Wait (not sleep) so pause/cancel takes effect during the backoff.
            if stop_event.wait(min(RETRY_BACKOFF_CAP, 2.0 * (2 ** (retries - 1)))):
                return pos
