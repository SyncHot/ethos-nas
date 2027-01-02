"""Offsite replication through rclone.

The primary backup is always a local hardlink snapshot. When a schedule enables
`remote`, the newest generation is mirrored to `<remote>:<path>/latest/` with
`rclone sync` (only the delta is transferred) and overwritten/deleted files are
moved into `<remote>:<path>/history/<generation>/`, pruned after `keep_days`.

Credentials live in rclone's own config, never in EthOS state or API payloads.
The API only lists remote names and tests connectivity.
"""

import asyncio
import base64
import datetime
import secrets
import json
import logging
import os
import shutil
from typing import Optional

from backend.config import settings
from backend.services.backup_proc import OperationHandle, run
from backend.services.backup_store import REMOTE_RE

logger = logging.getLogger("ethos-nas.services.backup_remote")


class RemoteUnavailable(RuntimeError):
    """rclone is not installed or not configured for the service user."""


def _config_args() -> list[str]:
    path = getattr(settings, "RCLONE_CONFIG", "") or ""
    return ["--config", path] if path else []


def rclone_path() -> Optional[str]:
    return shutil.which("rclone")


def list_remotes_sync() -> list[dict]:
    binary = rclone_path()
    if not binary:
        raise RemoteUnavailable(
            "rclone is not installed — update the Backup Manager package in Package Center "
            "to install dependencies, or install it manually with: sudo apt install rclone"
        )
    import subprocess

    try:
        result = subprocess.run(
            [binary, "listremotes", "--long", *_config_args()],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteUnavailable(str(exc)) from exc
    if result.returncode != 0:
        raise RemoteUnavailable((result.stderr or result.stdout or "rclone failed").strip()[-300:])
    remotes = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or not line.split()[0].endswith(":"):
            continue
        name = line.split()[0][:-1]
        if not REMOTE_RE.match(name):
            continue
        parts = line.split()
        remotes.append({"name": name, "type": parts[1] if len(parts) > 1 else ""})
    return remotes


async def list_remotes() -> list[dict]:
    return await asyncio.to_thread(list_remotes_sync)


async def test_remote(name: str) -> dict:
    if not REMOTE_RE.match(name or ""):
        return {"ok": False, "detail": "Invalid remote name"}
    try:
        remotes = await asyncio.to_thread(list_remotes_sync)
    except RemoteUnavailable as exc:
        return {"ok": False, "detail": str(exc)}
    if name not in {remote["name"] for remote in remotes}:
        return {"ok": False, "detail": f"Unknown rclone remote: {name}"}
    binary = rclone_path()
    if not binary:
        return {"ok": False, "detail": "rclone is not installed on this NAS — update Backup Manager in Package Center"}
    rc, _out, err = await run([binary, "lsd", f"{name}:", "--max-depth", "1", *_config_args()])
    detail = err.decode(errors="replace").strip()[-300:]
    return {"ok": rc == 0, "detail": detail or ("Remote is reachable" if rc == 0 else "rclone failed")}


async def replicate(local_dir: str, remote: dict, generation: str, op: OperationHandle) -> dict:
    """Mirror `local_dir` to `<remote>:<path>/latest/` with versioned history."""
    if not remote.get("enabled"):
        return {"status": "disabled", "detail": ""}
    name = str(remote.get("remote") or "")
    path = str(remote.get("path") or "").strip("/")
    if not REMOTE_RE.match(name) or not path:
        return {"status": "failed", "detail": "Remote configuration is incomplete"}
    binary = rclone_path()
    if not binary:
        return {"status": "failed", "detail": "rclone is not installed — update Backup Manager in Package Center"}

    try:
        remotes = await asyncio.to_thread(list_remotes_sync)
    except RemoteUnavailable as exc:
        return {"status": "failed", "detail": str(exc)}
    if name not in {entry["name"] for entry in remotes}:
        return {"status": "failed", "detail": f"Unknown rclone remote: {name}"}

    base = f"{name}:{path}"
    latest = f"{base}/latest"
    history = f"{base}/history/{generation}"
    args = [
        binary,
        "sync",
        local_dir,
        latest,
        "--checksum",
        "--create-empty-src-dirs",
        "--backup-dir",
        history,
        "--transfers",
        "4",
        "--checkers",
        "8",
        "--stats-one-line",
        *_config_args(),
    ]
    limit = str(remote.get("bwlimit") or "").strip()
    if limit:
        args += ["--bwlimit", limit]

    op.check()
    rc, out, err = await run(args, op=op, capture=True, timeout=14400)
    if rc != 0:
        detail = (err or out).decode(errors="replace").strip()[-300:]
        logger.warning("Backup %s: remote replication failed: %s", op.schedule_id, detail)
        return {"status": "failed", "detail": detail}

    # Post-sync integrity verification
    verify_status = "ok"
    verify_detail = ""
    try:
        op.check()
        check_args = [binary, "check", "--checksum", local_dir, latest, *_config_args()]
        rc_check, out_check, err_check = await run(check_args, op=op, capture=True, timeout=1800)
        output = (out_check or err_check).decode(errors="replace").strip()
        if rc_check == 0:
            verify_status = "ok"
            verify_detail = output or "No differences found"
            logger.info("Backup %s: remote verification ok for %s", op.schedule_id, latest)
        elif rc_check == 1:
            verify_status = "warning"
            verify_detail = output[-300:] if output else "Differences found"
            logger.warning("Backup %s: remote verification differences: %s", op.schedule_id, verify_detail)
        else:
            verify_status = "error"
            verify_detail = output[-300:] if output else f"rclone check exited {rc_check}"
            logger.warning("Backup %s: remote verification error: %s", op.schedule_id, verify_detail)
    except Exception as exc:
        logger.error("Backup %s: remote verification exception", op.schedule_id, exc_info=True)
        verify_status = "error"
        verify_detail = str(exc)[-300:]

    keep_days = int(remote.get("keep_days") or 30)
    prune = [binary, "delete", history, "--min-age", f"{keep_days}d", *_config_args()]
    rc_prune, _o, err_prune = await run(prune, op=op, capture=True)
    if rc_prune != 0:
        logger.warning(
            "Backup %s: remote history prune failed: %s", op.schedule_id, err_prune.decode(errors="replace")[-200:]
        )
    await run([binary, "rmdirs", history, "--leave-root", *_config_args()], capture=True)

    spec = {
        "status": "success",
        "detail": f"{latest} · history kept {keep_days} days",
        "verify_status": verify_status,
        "verify_detail": verify_detail,
    }
    if verify_status == "warning":
        spec["status"] = "warning"
    logger.info("Backup %s: replicated %s to %s", op.schedule_id, os.path.basename(local_dir), latest)
    return spec


def create_encrypted_remote(base_remote: str, remote_name: str, password: Optional[str] = None) -> dict:
    """Create an rclone crypt remote with generated passphrase and escrow key."""
    if not REMOTE_RE.match(base_remote or "") or not REMOTE_RE.match(remote_name or ""):
        raise ValueError("Invalid remote name")
    binary = rclone_path()
    if not binary:
        raise RemoteUnavailable("rclone not installed")
    # verify base remote exists
    try:
        remotes = list_remotes_sync()
    except RemoteUnavailable as exc:
        raise RemoteUnavailable(f"Cannot list remotes: {exc}") from exc
    if base_remote not in {r["name"] for r in remotes}:
        raise ValueError(f"Base remote {base_remote} not found")
    if remote_name in {r["name"] for r in remotes}:
        raise ValueError(f"Remote {remote_name} already exists")
    # generate passphrase if not supplied
    if not password:
        raw = secrets.token_bytes(32)
        password = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    # create rclone crypt remote
    salt = secrets.token_hex(16)
    args = [
        binary,
        "config",
        "create",
        remote_name,
        "crypt",
        "parent",
        base_remote,
        "password",
        password,
        "salt",
        salt,
    ] + _config_args()
    # run synchronously
    import subprocess

    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        safe_err = result.stderr.replace(password, "***")
        logger.error("rclone config create failed for %s: %s", remote_name, safe_err[:300])
        raise RuntimeError(f"rclone config create failed: {safe_err[:300]}")
    # escrow key
    escrow_dir = os.path.join(settings.DATA_DIR, "escrow", "remotes")
    os.makedirs(escrow_dir, exist_ok=True)
    escrow_path = os.path.join(escrow_dir, f"{remote_name}.key")
    metadata = {
        "remote_name": remote_name,
        "base_remote": base_remote,
        "created_at": datetime.datetime.utcnow().isoformat() + "Z",
        "password": password,
        "salt": salt,
    }
    tmp_path = escrow_path + ".tmp"
    # Create file with secure permissions from the start
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(metadata, f)
    except Exception:
        # Cleanup on failure to avoid leaving a readable secret
        try:
            os.unlink(tmp_path)
        except OSError:
            # best-effort cleanup — nothing to report
            pass
        raise
    os.replace(tmp_path, escrow_path)
    logger.info("Created encrypted rclone remote %s over %s (escrow %s)", remote_name, base_remote, escrow_path)
    return {
        "remote_name": remote_name,
        "base_remote": base_remote,
        "escrow_path": escrow_path,
        "password_masked": "***",
    }
