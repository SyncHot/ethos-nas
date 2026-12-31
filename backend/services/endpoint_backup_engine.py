"""Endpoint backup engine: rsync from device source to NAS repo."""

import asyncio
import logging
import os
import shutil
import time
from datetime import datetime
from typing import Optional

from backend.services.backup_proc import OperationHandle, run_streaming
from backend.services import endpoint_backup_store

logger = logging.getLogger("ethos-nas.services.endpoint_backup_engine")

def _generation_name(schedule: dict) -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H-%M-%S")

async def _rsync_copy(source: str, dest: str, op: OperationHandle) -> tuple[int, str]:
    def _noop(line: str): pass
    args = [
        "rsync",
        "-aHA",
        "--numeric-ids",
        "-S",
        "--info=progress2",
        "--stats",
        source + "/",
        dest + "/",
    ]
    rc, text = await run_streaming(args, op=op, on_line=_noop)
    return rc, text

async def run_endpoint_backup(schedule: dict, op: OperationHandle) -> dict:
    started = time.time()
    device_id_raw = schedule.get("device_id")
    if not isinstance(device_id_raw, str):
        return {"status": "failed", "error": "Device id missing or invalid", "generation": None}
    device_id = device_id_raw
    device = endpoint_backup_store.find_device(device_id)
    if not device:
        return {"status": "failed", "error": f"Device {device_id} not found", "generation": None}
    source = device.get("source_path")
    if not source or not os.path.isdir(source):
        return {"status": "skipped", "error": "Source path missing or not a directory", "generation": None}
    dest_base = os.path.abspath(schedule.get("destination") or "")
    if not dest_base:
        return {"status": "failed", "error": "Destination not set", "generation": None}
    os.makedirs(dest_base, exist_ok=True)
    generation = _generation_name(schedule)
    workspace = os.path.join(dest_base, ".tmp-" + op.op_id)
    if os.path.isdir(workspace):
        shutil.rmtree(workspace)
    os.makedirs(workspace, exist_ok=True)
    data_dir = os.path.join(workspace, "data")
    os.makedirs(data_dir, exist_ok=True)
    op.set_phase("copying", f"copying from {device.get('name')}")
    try:
        rc, text = await _rsync_copy(source, data_dir, op)
        if rc != 0:
            shutil.rmtree(workspace, ignore_errors=True)
            return {"status": "failed", "error": f"rsync exit {rc}", "generation": None}
    except Exception as exc:
        shutil.rmtree(workspace, ignore_errors=True)
        logger.error("Endpoint backup %s failed", schedule.get("id"), exc_info=True)
        return {"status": "failed", "error": str(exc), "generation": None}
    final_dir = os.path.join(dest_base, "snapshots", generation)
    os.makedirs(final_dir, exist_ok=True)
    shutil.move(data_dir, os.path.join(final_dir, "data"))
    # Write manifest
    manifest_path = os.path.join(final_dir, "manifest.json")
    manifest = {
        "version": 1,
        "generation": generation,
        "schedule_id": schedule.get("id"),
        "device_id": device_id,
        "device_name": device.get("name"),
        "created_at": endpoint_backup_store.now_iso(),
        "finished_at": endpoint_backup_store.now_iso(),
        "duration_seconds": round(time.time() - started, 1),
        "status": "complete",
    }
    with open(manifest_path, "w", encoding="utf-8") as f:
        import json
        json.dump(manifest, f)
    # Update device last result
    endpoint_backup_store.update_device(device_id, {
        "last_result": "success",
        "last_run_at": manifest["created_at"],
        "last_generation": generation,
    })
    # Append history
    endpoint_backup_store.append_history({
        "device_id": device_id,
        "schedule_id": schedule.get("id"),
        "generation": generation,
        "status": "success",
        "error": "",
        "duration_seconds": manifest["duration_seconds"],
    })
    return {
        "status": "success",
        "generation": generation,
        "duration_seconds": manifest["duration_seconds"],
        "error": "",
    }

async def run_restore(schedule: dict, generation: str, target: str, op: OperationHandle) -> dict:
    started = time.time()
    dest_base = os.path.abspath(schedule.get("destination") or "")
    src_dir = os.path.join(dest_base, "snapshots", generation)
    if not os.path.isdir(src_dir):
        return {"status": "failed", "error": "Generation not found", "bytes_total": 0}
    target_path = os.path.abspath(os.path.expanduser(target))
    os.makedirs(target_path, exist_ok=True)
    op.set_phase("restoring", f"restoring {generation}")
    rc, text = await _rsync_copy(src_dir, target_path, op)
    if rc != 0:
        return {"status": "failed", "error": f"rsync exit {rc}", "bytes_total": 0}
    return {
        "status": "success",
        "generation": generation,
        "bytes_total": 0,
        "duration_seconds": round(time.time() - started, 1),
    }