"""Cloud Sync service (rclone wrapper).

Provides sync execution with direction handling, schedule tracking, history, and credential masking.
"""

import asyncio
import logging
import os
import shutil
import time
from typing import Optional

from backend.config import settings
from backend.services import json_store
from backend.services.backup_proc import OperationHandle, run
from backend.services.cloud_sync_store import add_history, load_history, patch_schedule, now_iso

logger = logging.getLogger("ethos-nas.services.cloud_sync_service")


def rclone_path() -> Optional[str]:
    return shutil.which("rclone")


def _config_args() -> list[str]:
    path = getattr(settings, "RCLONE_CONFIG", "") or ""
    return ["--config", path] if path else []


async def list_remotes() -> list[dict]:
    binary = rclone_path()
    if not binary:
        raise RuntimeError("rclone not installed")
    import subprocess

    result = await asyncio.to_thread(
        subprocess.run,
        [binary, "listremotes", "--long", *_config_args()],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    remotes = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line or not line.split()[0].endswith(":"):
            continue
        name = line.split()[0][:-1]
        parts = line.split()
        remotes.append({"name": name, "type": parts[1] if len(parts) > 1 else ""})
    return remotes


async def test_remote(name: str) -> dict:
    binary = rclone_path()
    if not binary:
        return {"ok": False, "detail": "rclone not installed"}
    rc, out, err = await run([binary, "lsd", f"{name}:", "--max-depth", "1", *_config_args()])
    detail = err.decode(errors="replace").strip()[-300:]
    return {"ok": rc == 0, "detail": detail or "Remote reachable"}


async def sync_schedule(schedule: dict, op: OperationHandle) -> dict:
    schedule_id = schedule.get("id")
    name = schedule.get("name") or schedule_id
    source = schedule.get("source")
    remote = schedule.get("remote")
    remote_path = schedule.get("remote_path")
    direction = schedule.get("direction", "oneway_up")
    bwlimit = schedule.get("bwlimit", "").strip()

    if not source or not remote or not remote_path:
        detail = "Schedule incomplete"
        patch_schedule(
            str(schedule_id or ""), {"last_run_at": now_iso(), "last_status": "failed", "last_error": detail}
        )
        add_history(
            {
                "schedule_id": str(schedule_id or ""),
                "run_at": now_iso(),
                "status": "failed",
                "direction": direction,
                "error": detail,
            }
        )
        return {"status": "failed", "detail": detail}

    if not os.path.isdir(source):
        detail = f"Source missing: {source}"
        patch_schedule(
            str(schedule_id or ""), {"last_run_at": now_iso(), "last_status": "failed", "last_error": detail}
        )
        add_history(
            {
                "schedule_id": str(schedule_id or ""),
                "run_at": now_iso(),
                "status": "failed",
                "direction": direction,
                "error": detail,
            }
        )
        return {"status": "failed", "detail": detail}

    binary = rclone_path()
    if not binary:
        detail = "rclone not installed"
        patch_schedule(
            str(schedule_id or ""), {"last_run_at": now_iso(), "last_status": "failed", "last_error": detail}
        )
        add_history(
            {
                "schedule_id": str(schedule_id or ""),
                "run_at": now_iso(),
                "status": "failed",
                "direction": direction,
                "error": detail,
            }
        )
        return {"status": "failed", "detail": detail}

    remote_dest = f"{remote}:{remote_path}"
    args_base = [
        binary,
        "sync",
        source,
        remote_dest,
        "--create-empty-src-dirs",
        "--transfers",
        "4",
        "--checkers",
        "8",
        *_config_args(),
    ]
    if bwlimit:
        args_base += ["--bwlimit", bwlimit]

    # For twoway we run sync both ways sequentially
    overall_status = "success"
    overall_detail = ""

    try:
        if direction == "oneway_down":
            # download remote to local
            args = [
                binary,
                "sync",
                remote_dest,
                source,
                "--create-empty-src-dirs",
                "--transfers",
                "4",
                "--checkers",
                "8",
                *_config_args(),
            ]
            if bwlimit:
                args += ["--bwlimit", bwlimit]
            op.check()
            rc, out, err = await run(args, op=op, capture=True, timeout=14400)
            overall_detail = err.decode(errors="replace").strip()[-300:]
            if rc != 0:
                overall_status = "failed"
        else:
            # oneway_up or twoway: upload first
            op.check()
            rc, out, err = await run(args_base, op=op, capture=True, timeout=14400)
            overall_detail = err.decode(errors="replace").strip()[-300:]
            if rc != 0:
                overall_status = "failed"
            else:
                overall_status = "success"
                # for twoway, also download changes
                if direction == "twoway":
                    args_down = [
                        binary,
                        "sync",
                        remote_dest,
                        source,
                        "--create-empty-src-dirs",
                        "--transfers",
                        "4",
                        "--checkers",
                        "8",
                        *_config_args(),
                    ]
                    if bwlimit:
                        args_down += ["--bwlimit", bwlimit]
                    op.check()
                    rc2, out2, err2 = await run(args_down, op=op, capture=True, timeout=14400)
                    if rc2 != 0:
                        overall_status = "warning"
                        overall_detail += " download step failed"
        # Verify quick checksum for upload direction
        verify_detail = ""
        if direction in ("oneway_up", "twoway"):
            op.check()
            check_args = [binary, "check", "--checksum", source, remote_dest, *_config_args()]
            rc_check, out_check, err_check = await run(check_args, op=op, capture=True, timeout=1800)
            output = (out_check or err_check).decode(errors="replace").strip()
            if rc_check == 0:
                verify_detail = "verified"
            else:
                verify_detail = output[-200:]
    except Exception as exc:
        logger.error("Cloud sync %s exception", schedule_id, exc_info=True)
        overall_status = "failed"
        overall_detail = str(exc)[-300:]

    patch_schedule(
        str(schedule_id or ""), {"last_run_at": now_iso(), "last_status": overall_status, "last_error": overall_detail}
    )
    add_history(
        {
            "schedule_id": str(schedule_id or ""),
            "run_at": now_iso(),
            "status": overall_status,
            "direction": direction,
            "error": overall_detail,
            "verify": verify_detail,
        }
    )

    logger.info("Cloud sync %s finished with %s", name, overall_status)
    return {"status": overall_status, "detail": overall_detail, "verify": verify_detail}
