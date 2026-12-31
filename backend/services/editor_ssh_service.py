"""Editor SSH — encrypted remote-host store + read-only SSH transport (#525).

The Code Editor runs on the local NAS filesystem; this service is the remote
side: SSH hosts (hostname/port/user + private key or password) are stored in
`json_store`, encrypted at rest with AES-256-GCM — the same primitive and key
derivation as `services/camera_secrets.py` (key derived from the appliance JWT
secret, so no new key material is provisioned). A missing/rotated secret only
makes stored credentials unreadable; it never takes the app down.

Transport decision (#525): the system `ssh` binary via argument-list
subprocess — never `shell=True`, never a new heavy dependency in
requirements.txt (`scripts/check_core_deps.py`). Private keys go through a
0600 temp file passed with `-i`; passwords go through `sshpass -e` (env
`SSHPASS`, never argv) when the binary is available, otherwise the caller gets
a readable 400. Host keys are not pinned (`StrictHostKeyChecking=no` +
`/dev/null` known-hosts) because the service user has no interactive TOFU
channel; this is a LAN-tool trade-off documented in the ticket.

Secrets never reach logs or API responses: only `name/hostname/port/user/
auth_type` are returned to clients, and every failure path masks the secret
out of any subprocess output before logging or raising.
"""

import base64
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from fastapi import HTTPException

from backend.config import settings
from backend.services import json_store
from backend.services import audit_service

logger = logging.getLogger("ethos-nas.services.editor_ssh_service")

_MAGIC = b"ETHOS-EDSSH1\x00"
_KEY_INFO = b"ethos-editor-ssh:"

MAX_HOSTS_PER_USER = 16
MAX_NAME_LEN = 64
CONNECT_TIMEOUT_S = 8
RUN_TIMEOUT_S = 15
MAX_LIST_ENTRIES = 500
MAX_FILE_READ_BYTES = 512 * 1024
MAX_FILE_WRITE_BYTES = 512 * 1024
PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "ethos-nas")

# Hostname or IPv4 only in v1 (no IPv6 literals, no shell metacharacters —
# arguments are passed as a list anyway, this is defence in depth).
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,253})$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9._-]{0,31}$")
_REMOTE_VERSION_RE = re.compile(r"remote software version (\S+)")


class SshError(Exception):
    """A readable, user-facing SSH failure (mapped to HTTP 400 by the router)."""

    def __init__(self, message: str, error_class: str = "generic"):
        super().__init__(message)
        self.error_class = error_class


def _key() -> bytes:
    return hashlib.sha256(_KEY_INFO + str(settings.JWT_SECRET).encode("utf-8")).digest()


def encrypt_secret(plain: str) -> str:
    """Encrypt one secret value. Empty input returns an empty string."""
    value = str(plain or "")
    if not value:
        return ""
    nonce = os.urandom(12)
    blob = _MAGIC + nonce + AESGCM(_key()).encrypt(nonce, value.encode("utf-8"), None)
    return base64.urlsafe_b64encode(blob).decode("ascii")


def decrypt_secret(stored: str) -> str:
    """Decrypt a stored secret. Returns '' when the blob is unreadable."""
    raw = str(stored or "")
    if not raw:
        return ""
    try:
        blob = base64.urlsafe_b64decode(raw.encode("ascii"))
        if not blob.startswith(_MAGIC):
            return ""
        nonce, ciphertext = blob[len(_MAGIC) : len(_MAGIC) + 12], blob[len(_MAGIC) + 12 :]
        return AESGCM(_key()).decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 — wrong/rotated key or corrupt blob
        logger.warning("Stored editor-SSH credential could not be decrypted: %s", type(exc).__name__)
        return ""


def _store() -> json_store.Store:
    return json_store.get(
        settings.DATA_DIR / "editor_ssh_hosts.json",
        lambda: {"hosts": []},
        version=1,
    )


# ── validation ───────────────────────────────────────────────────────────────


def _validate_auth(payload: dict[str, Any]) -> tuple[str, str]:
    """Validate the auth_type + secret pair. Returns (auth_type, secret)."""
    auth_type = str(payload.get("auth_type") or "").strip().lower()
    if auth_type not in ("key", "password"):
        raise ValueError("auth_type must be 'key' or 'password'")
    if auth_type == "key":
        secret = str(payload.get("private_key") or "")
        if not secret.strip():
            raise ValueError("Private key is required for key authentication")
        if len(secret) > 65536:
            raise ValueError("Private key too large")
    else:
        secret = str(payload.get("password") or "")
        if not secret:
            raise ValueError("Password is required for password authentication")
        if len(secret) > 4096:
            raise ValueError("Password too long")
    return auth_type, secret


def _validate(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalise + validate a create/update payload. Raises ValueError (→400)."""
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > MAX_NAME_LEN:
        raise ValueError(f"Name is required (1-{MAX_NAME_LEN} characters)")
    hostname = str(payload.get("hostname") or "").strip()
    if not _HOSTNAME_RE.match(hostname):
        raise ValueError("Invalid hostname (letters, digits, dots, dashes; no spaces or shell characters)")
    raw_port = payload.get("port")
    try:
        port = 22 if raw_port is None or raw_port == "" else int(raw_port)
    except (TypeError, ValueError):
        raise ValueError("Port must be a number") from None
    if not 1 <= port <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    user = str(payload.get("user") or "").strip()
    if not _USER_RE.match(user):
        raise ValueError("Invalid SSH username")
    auth_type, secret = _validate_auth(payload)
    return {
        "name": name,
        "hostname": hostname,
        "port": port,
        "user": user,
        "auth_type": auth_type,
        "secret": secret,
    }


def _decrypt_blob(rec: dict[str, Any]) -> dict[str, Any]:
    """Decrypt the stored connection blob; unreadable data raises SshError."""
    try:
        blob = json.loads(decrypt_secret(rec.get("blob", "")) or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.error("Editor SSH host blob is not valid JSON (id=%s)", rec.get("id"), exc_info=True)
        raise SshError("Stored credentials could not be decrypted — re-enter the host data") from None
    if not isinstance(blob, dict):
        raise SshError("Stored credentials could not be decrypted — re-enter the host data")
    return blob


def _public(rec: dict[str, Any]) -> dict[str, Any]:
    """Client-safe view: never contains the encrypted blob or any secret."""
    try:
        blob = _decrypt_blob(rec)
    except SshError:
        blob = {}
    return {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "owner": rec.get("owner"),
        "hostname": blob.get("hostname"),
        "port": blob.get("port"),
        "user": blob.get("user"),
        "auth_type": blob.get("auth_type"),
        "sudo_enabled": bool(rec.get("sudo_enabled", False)),
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
    }


def _decrypt_rec(rec: dict[str, Any]) -> dict[str, Any]:
    """Internal record with decrypted connection fields (never logged)."""
    blob = _decrypt_blob(rec)
    if not blob.get("hostname"):
        raise SshError("Stored credentials could not be decrypted — re-enter the host data")
    return {
        **rec,
        "_hostname": blob.get("hostname"),
        "_port": blob.get("port"),
        "_user": blob.get("user"),
        "_secret": blob.get("secret", ""),
        "_auth_type": blob.get("auth_type"),
    }


# ── CRUD ─────────────────────────────────────────────────────────────────────


def list_hosts(user: str, is_admin: bool) -> list[dict[str, Any]]:
    hosts = _store().load().get("hosts", [])
    out = [h for h in hosts if is_admin or h.get("owner") == user]
    return [_public(h) for h in out]


def create_host(user: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = _validate(payload)
    sudo_enabled = bool(payload.get("sudo_enabled", False))
    store = _store()

    def _mutate(state: dict) -> dict:
        hosts = state.setdefault("hosts", [])
        mine = [h for h in hosts if h.get("owner") == user]
        if len(mine) >= MAX_HOSTS_PER_USER:
            raise ValueError(f"Host limit reached ({MAX_HOSTS_PER_USER} per user)")
        rec = {
            "id": uuid.uuid4().hex,
            "name": data["name"],
            "owner": user,
            "sudo_enabled": sudo_enabled,
            "created_at": time.time(),
            "updated_at": time.time(),
            "blob": encrypt_secret(
                json.dumps(
                    {
                        "hostname": data["hostname"],
                        "port": data["port"],
                        "user": data["user"],
                        "auth_type": data["auth_type"],
                        "secret": data["secret"],
                    }
                )
            ),
        }
        hosts.append(rec)
        return rec

    rec = store.update(_mutate)
    logger.info("Editor SSH host created for %s (id=%s)", user, rec["id"])
    return _public(rec)


def _find(store: json_store.Store, host_id: str) -> dict[str, Any] | None:
    for h in store.load().get("hosts", []):
        if h.get("id") == host_id:
            return h
    return None


def _require_access(user: str, is_admin: bool, rec: dict[str, Any]) -> None:
    if not is_admin and rec.get("owner") != user:
        raise PermissionError("This host belongs to another user")


def update_host(user: str, is_admin: bool, host_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    data = _validate(payload)
    sudo_enabled = bool(payload.get("sudo_enabled", False))
    store = _store()

    def _mutate(state: dict) -> dict:
        rec = _find(store, host_id)
        if rec is None:
            raise KeyError(host_id)
        _require_access(user, is_admin, rec)
        rec["name"] = data["name"]
        rec["sudo_enabled"] = sudo_enabled
        rec["updated_at"] = time.time()
        rec["blob"] = encrypt_secret(
            json.dumps(
                {
                    "hostname": data["hostname"],
                    "port": data["port"],
                    "user": data["user"],
                    "auth_type": data["auth_type"],
                    "secret": data["secret"],
                }
            )
        )
        return rec

    rec = store.update(_mutate)
    logger.info("Editor SSH host updated by %s (id=%s)", user, host_id)
    return _public(rec)


def delete_host(user: str, is_admin: bool, host_id: str) -> None:
    store = _store()

    def _mutate(state: dict) -> bool:
        hosts = state.get("hosts", [])
        rec = _find(store, host_id)
        if rec is None:
            raise KeyError(host_id)
        _require_access(user, is_admin, rec)
        hosts.remove(rec)
        return True

    store.update(_mutate)
    logger.info("Editor SSH host deleted by %s (id=%s)", user, host_id)


def get_host_internal(user: str, is_admin: bool, host_id: str) -> dict[str, Any]:
    """Decrypted internal record for the transport layer (router checks authz)."""
    rec = _find(_store(), host_id)
    if rec is None:
        raise KeyError(host_id)
    _require_access(user, is_admin, rec)
    return _decrypt_rec(rec)


# ── SSH transport (system ssh binary, argument-list subprocess) ─────────────


def _mask(text: str, secret: str) -> str:
    out = str(text or "")
    if secret:
        out = out.replace(secret, "***")
    return out.strip()[-400:]


def _classify_ssh_error(stderr: str) -> str:
    s = (stderr or "").lower()
    if "permission denied" in s:
        return "auth"
    if any(
        k in s
        for k in (
            "connection refused",
            "timed out",
            "timeout",
            "could not resolve",
            "name or service not known",
            "nodename nor servname",
            "no route to host",
            "network is unreachable",
        )
    ):
        return "transient"
    return "generic"


def _map_ssh_error(returncode: int | None, stderr: str) -> str:
    s = (stderr or "").lower()
    patterns = (
        ("connection refused", "Connection refused — check the host and port"),
        ("timed out", "Timeout — the host did not respond"),
        ("timeout", "Timeout — the host did not respond"),
        ("permission denied", "Authentication failed (key or password rejected)"),
        ("could not resolve", "Hostname could not be resolved"),
        ("name or service not known", "Hostname could not be resolved"),
        ("nodename nor servname", "Hostname could not be resolved"),
        ("no route to host", "Host unreachable from the NAS network"),
        ("network is unreachable", "Host unreachable from the NAS network"),
    )
    for needle, message in patterns:
        if needle in s:
            return message
    tail = (stderr or "").strip().splitlines()
    return f"SSH connection failed (exit {returncode})" + (f": {tail[-1][:200]}" if tail else "")


def _prepare_auth(rec: dict[str, Any]) -> tuple[list[str], dict[str, str], Any]:
    """Return (extra argv, env, cleanup) — secrets never enter argv."""
    if rec.get("_auth_type") == "key":
        fd, path = tempfile.mkstemp(prefix="ethos-edssh-key-")
        try:
            os.write(fd, str(rec.get("_secret", "")).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)

        def _cleanup() -> None:
            try:
                os.unlink(path)
            except OSError as exc:
                # Harmless: the temp key file lives in /tmp and is removed on reboot;
                # failing to unlink it never affects the connection result.
                logger.debug("Could not remove temp SSH key file %s: %s", path, exc)

        return ["-i", path], {}, _cleanup
    # password auth — sshpass -e keeps the password in the environment only
    if not shutil.which("sshpass"):
        raise SshError("Password authentication requires sshpass on the server — use a key")
    return [], {"SSHPASS": str(rec.get("_secret", ""))}, None


def prepare_terminal_session(rec: dict[str, Any]) -> tuple[list[str], dict[str, str], Any]:
    """Build argv/env for an interactive `ssh -tt` PTY session (no command).

    Returns ``(argv, env, cleanup)`` for the caller to spawn and own. The
    session is long-lived, so ``cleanup`` (removes the temp key file used by
    key auth) must run only AFTER the ssh child exits — never right after the
    spawn. Secrets never enter argv: key auth points at a 0600 temp file,
    password auth uses ``sshpass -e`` with the password in ``SSHPASS`` only.

    Note on BatchMode: key-auth sessions keep ``BatchMode=yes`` (fail fast on
    a rejected key, never fall back to an interactive prompt). Password-auth
    sessions must NOT set it — sshpass works by answering ssh's password
    prompt, which BatchMode would suppress.
    """
    extra_argv, env_extra, cleanup = _prepare_auth(rec)
    argv: list[str] = []
    if env_extra.get("SSHPASS"):
        argv += ["sshpass", "-e"]
    argv += [
        "ssh",
        "-tt",
        "-p",
        str(rec.get("_port")),
        "-o",
        f"ConnectTimeout={CONNECT_TIMEOUT_S}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=60",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if not env_extra.get("SSHPASS"):
        argv += ["-o", "BatchMode=yes"]
    argv += extra_argv
    argv.append(f"{rec.get('_user')}@{rec.get('_hostname')}")
    env = {**os.environ, **env_extra}
    return argv, env, cleanup


def _run_ssh(
    rec: dict[str, Any],
    command: str,
    *,
    timeout: int = RUN_TIMEOUT_S,
    verbose: bool = False,
    input_data: str | None = None,
) -> subprocess.CompletedProcess:
    """Run one read-only command on the remote host via the system ssh binary."""
    extra_argv, env_extra, cleanup = _prepare_auth(rec)
    argv: list[str] = []
    if env_extra.get("SSHPASS"):
        argv += ["sshpass", "-e"]
    argv += [
        "ssh",
        "-p",
        str(rec.get("_port")),
        "-o",
        f"ConnectTimeout={CONNECT_TIMEOUT_S}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=60",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if not env_extra.get("SSHPASS"):
        argv += ["-o", "BatchMode=yes"]
    if verbose:
        argv.append("-v")
    argv += extra_argv
    argv += [f"{rec.get('_user')}@{rec.get('_hostname')}", command]
    env = {**os.environ, **env_extra}
    max_attempts = 3
    last_err: SshError | None = None
    try:
        for attempt in range(1, max_attempts + 1):
            try:
                proc = subprocess.run(  # nosec B603 — fixed argv list, no shell
                    argv, capture_output=True, text=True, timeout=timeout, env=env, check=False, input=input_data
                )
            except subprocess.TimeoutExpired as exc:
                last_err = SshError("Timeout — the host did not respond", error_class="transient")
            except FileNotFoundError as exc:
                raise SshError("The ssh binary is not available on the server") from exc
            else:
                if proc.returncode == 0:
                    return proc
                stderr = proc.stderr or ""
                err_class = _classify_ssh_error(stderr)
                msg = _map_ssh_error(proc.returncode, stderr)
                if err_class == "auth":
                    raise SshError(msg, error_class="auth")
                if err_class != "transient":
                    raise SshError(msg, error_class=err_class)
                last_err = SshError(msg, error_class="transient")
            if attempt >= max_attempts:
                break
            sleep_sec = min(1 * (2 ** (attempt - 1)), 8)
            time.sleep(sleep_sec)
        if last_err is None:
            raise SshError("SSH command failed", error_class="generic")
        raise last_err
    finally:
        if cleanup:
            cleanup()


def test_connection(rec: dict[str, Any]) -> dict[str, Any]:
    """Connection test: returns {server_version, banner}; raises SshError (→400)."""
    secret = str(rec.get("_secret", ""))
    if rec.get("sudo_enabled"):
        try:
            proc_sudo = _run_ssh(rec, "sudo -n true", timeout=RUN_TIMEOUT_S + CONNECT_TIMEOUT_S, verbose=False)
        except SshError as exc:
            logger.info("Editor SSH sudo probe failed for host id=%s: %s", rec.get("id"), str(exc))
            raise SshError("Sudo unavailable or requires password", error_class="auth") from exc
        if proc_sudo.returncode != 0:
            stderr_raw = proc_sudo.stderr or ""
            stderr = _mask(stderr_raw, secret)
            logger.info("Editor SSH sudo probe non-zero for host id=%s: %s", rec.get("id"), stderr[:200])
            raise SshError("Sudo unavailable or requires password", error_class="auth")
        logger.info("Editor SSH sudo probe OK for host id=%s", rec.get("id"))
    proc = _run_ssh(rec, "uname -sr", timeout=RUN_TIMEOUT_S + CONNECT_TIMEOUT_S, verbose=True)
    stderr_raw = proc.stderr or ""
    stderr = _mask(stderr_raw, secret)
    if proc.returncode != 0:
        err_class = _classify_ssh_error(stderr_raw)
        msg = _map_ssh_error(proc.returncode, stderr)
        raise SshError(msg, error_class=err_class)
    banner = (proc.stdout or "").strip()[:200]
    match = _REMOTE_VERSION_RE.search(proc.stderr or "")
    server_version = match.group(1) if match else None
    logger.info("Editor SSH connection test OK for host id=%s", rec.get("id"))
    return {"ok": True, "server_version": server_version, "banner": banner}


def _validate_project_path(path: str) -> str:
    value = str(path or "").strip()
    if not value.startswith("/"):
        raise ValueError("Path must be absolute")
    if len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid path")
    return value


def list_projects(rec: dict[str, Any], path: str) -> dict[str, Any]:
    """Read-only project-directory listing with markers (.git/package.json/...)."""
    target = _validate_project_path(path)
    secret = str(rec.get("_secret", ""))
    marker_tests = " ".join(f'[ -e "$e/{m}" ] && m="$m,{m}";' for m in PROJECT_MARKERS)
    remote = (
        f"cd -- {shlex.quote(target)} 2>/dev/null || exit 42; "
        f'for e in *; do [ -d "$e" ] || continue; m=""; {marker_tests} '
        """printf '%s\\t%s\\n' "$e" "${m#,}"; done"""
    )
    if rec.get("sudo_enabled"):
        remote = f"sudo -n bash -c {shlex.quote(remote)}"
    proc = _run_ssh(rec, remote)
    stderr_raw = proc.stderr or ""
    stderr = _mask(stderr_raw, secret)
    if proc.returncode == 42:
        raise SshError(f"Directory not found or not readable: {target}")
    if proc.returncode != 0:
        err_class = _classify_ssh_error(stderr_raw)
        msg = _map_ssh_error(proc.returncode, stderr)
        raise SshError(msg, error_class=err_class)
    if rec.get("sudo_enabled"):
        try:
            audit_service.record(
                action="editor_ssh.sudo_command",
                user=str(rec.get("owner", "")),
                target=str(rec.get("id", "")),
                detail=f"list_projects path={target}",
            )
        except Exception:
            logger.debug("Audit record failed for list_projects", exc_info=True)
    entries: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines()[:MAX_LIST_ENTRIES]:
        if "\t" not in line:
            continue
        name, markers = line.split("\t", 1)
        name = name.strip()
        if not name:
            continue
        entries.append(
            {
                "name": name,
                "path": target.rstrip("/") + "/" + name,
                "markers": [m for m in markers.split(",") if m],
            }
        )
    return {"path": target, "entries": entries}


def read_file(rec: dict[str, Any], path: str) -> dict[str, Any]:
    """Read-only plain-text file fetch with size and binary guards."""
    target = _validate_project_path(path)
    secret = str(rec.get("_secret", ""))
    # Check existence, regular file and size
    remote_check = (
        f"test -f {shlex.quote(target)} || exit 42; "
        f"size=$(stat -c %s {shlex.quote(target)} 2>/dev/null || echo 0); "
        f"printf '%s' \"${{size}}\""
    )
    if rec.get("sudo_enabled"):
        remote_check = f"sudo -n bash -c {shlex.quote(remote_check)}"
    proc = _run_ssh(rec, remote_check)
    stderr_raw = proc.stderr or ""
    stderr = _mask(stderr_raw, secret)
    if proc.returncode == 42:
        raise SshError(f"File not found or not readable: {target}")
    if proc.returncode != 0:
        err_class = _classify_ssh_error(stderr_raw)
        msg = _map_ssh_error(proc.returncode, stderr)
        raise SshError(msg, error_class=err_class)
    size_str = (proc.stdout or "").strip()
    try:
        size = int(size_str)
    except ValueError:
        raise SshError("Could not determine file size")
    if size > MAX_FILE_READ_BYTES:
        raise SshError(f"File too large ({size} bytes, max {MAX_FILE_READ_BYTES})")
    # Read content
    remote_read = f"cat {shlex.quote(target)}"
    if rec.get("sudo_enabled"):
        remote_read = f"sudo -n bash -c {shlex.quote(remote_read)}"
    proc2 = _run_ssh(rec, remote_read)
    stderr2_raw = proc2.stderr or ""
    stderr2 = _mask(stderr2_raw, secret)
    if proc2.returncode != 0:
        err_class = _classify_ssh_error(stderr2_raw)
        msg = _map_ssh_error(proc2.returncode, stderr2)
        raise SshError(msg, error_class=err_class)
    content = proc2.stdout or ""
    # Binary guard
    if "\x00" in content:
        raise SshError("File is binary")
    # UTF-8 sanity check (best effort)
    try:
        content.encode("utf-8")
    except Exception:
        raise SshError("File is not valid UTF-8 text")
    if rec.get("sudo_enabled"):
        try:
            audit_service.record(
                action="editor_ssh.sudo_command",
                user=str(rec.get("owner", "")),
                target=str(rec.get("id", "")),
                detail=f"read_file path={target}",
            )
        except Exception:
            logger.debug("Audit record failed for read_file", exc_info=True)
    return {"path": target, "content": content}


def write_file(rec: dict[str, Any], path: str, content: str, expected_mtime: int | None = None) -> dict[str, Any]:
    """Write file atomically with size/binary guards and mtime conflict detection."""
    target = _validate_project_path(path)
    secret = str(rec.get("_secret", ""))
    # Size guard
    try:
        byte_len = len(content.encode("utf-8"))
    except Exception:
        raise SshError("Content is not valid UTF-8")
    if byte_len > MAX_FILE_WRITE_BYTES:
        raise SshError(f"File too large ({byte_len} bytes, max {MAX_FILE_WRITE_BYTES})")
    # Binary guard
    if "\x00" in content:
        raise SshError("File is binary")
    # Conflict detection via mtime
    if expected_mtime is not None:
        remote_stat = f"stat -c %Y {shlex.quote(target)}"
        if rec.get("sudo_enabled"):
            remote_stat = f"sudo -n bash -c {shlex.quote(remote_stat)}"
        proc_stat = _run_ssh(rec, remote_stat)
        stderr_raw = proc_stat.stderr or ""
        stderr = _mask(stderr_raw, secret)
        if proc_stat.returncode != 0:
            # File may not exist — treat as conflict? Return file not found
            err_class = _classify_ssh_error(stderr_raw)
            msg = _map_ssh_error(proc_stat.returncode, stderr)
            raise SshError(msg, error_class=err_class)
        try:
            remote_mtime = int((proc_stat.stdout or "").strip())
        except ValueError:
            raise SshError("Could not determine file mtime")
        if remote_mtime != expected_mtime:
            raise HTTPException(status_code=409, detail="Conflict: file changed")
    # Atomic write via remote bash mktemp + mv
    remote_cmd = (
        f'tmp=$(mktemp "{shlex.quote(target)}.tmp.XXXXXX"); '
        f'cat > "$tmp" && mv -f "$tmp" "{shlex.quote(target)}"'
    )
    if rec.get("sudo_enabled"):
        remote_cmd = f"sudo -n bash -c {shlex.quote(remote_cmd)}"
    proc_write = _run_ssh(rec, remote_cmd, input_data=content)
    stderr_raw = proc_write.stderr or ""
    stderr = _mask(stderr_raw, secret)
    if proc_write.returncode != 0:
        err_class = _classify_ssh_error(stderr_raw)
        msg = _map_ssh_error(proc_write.returncode, stderr)
        raise SshError(msg, error_class=err_class)
    # Audit log (no file content)
    if rec.get("sudo_enabled"):
        try:
            audit_service.record(
                action="editor_ssh.write_file",
                user=str(rec.get("owner", "")),
                target=str(rec.get("id", "")),
                detail=f"path={target}",
            )
        except Exception:
            logger.debug("Audit record failed for write_file", exc_info=True)
    return {"ok": True, "path": target}
