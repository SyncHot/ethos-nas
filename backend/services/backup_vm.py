"""VM backup helpers for VMM-managed VMs.

Quiesce/stop → copy qcow2 disk → restart. The backup engine treats VMs
as first-class schedule items so they appear in backup-manager with
retention and verify like folders/docker/packages.
"""

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from backend.services.backup_proc import OperationHandle, run
from backend.services.backup_store import safe_name

logger = logging.getLogger("ethos-nas.services.backup_vm")

VMM_API_BASE = os.environ.get("VMM_API_BASE", "http://127.0.0.1:8095/api")
VM_ROOT = Path(os.environ.get("VMM_HOST_ROOT", "/vmhost"))
VMHOST_PATHS = [VM_ROOT / p for p in ("home", "mnt", "media")]


def _vm_disk_path(vm_id: str) -> Optional[Path]:
    # Find disk path via VMM data store. For simplicity we look for
    # /ethos-vm/<vm_id>/disk0.qcow2 under the three host roots.
    for root in VMHOST_PATHS:
        candidate = root / "ethos-vm" / vm_id / "disk0.qcow2"
        if candidate.exists():
            return candidate
    return None


async def _api_call(method: str, path: str, op: OperationHandle) -> tuple[int, str]:
    args = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", method, f"{VMM_API_BASE}{path}"]
    rc, out, err = await run(args, op=op, capture=True)
    return rc, out.decode().strip()


async def stop_vm(vm_id: str, op: OperationHandle) -> None:
    op.set_phase("quiesce", f"stopping VM {vm_id}")
    rc, code = await _api_call("POST", f"/vms/{vm_id}/stop", op)
    if rc != 0 or code not in ("200", "204"):
        raise RuntimeError(f"Could not stop VM {vm_id}: curl rc={rc} http={code}")


async def start_vm(vm_id: str, op: OperationHandle) -> None:
    op.set_phase("quiesce", f"starting VM {vm_id}")
    rc, code = await _api_call("POST", f"/vms/{vm_id}/start", op)
    if rc != 0 or code not in ("200", "204"):
        raise RuntimeError(f"Could not start VM {vm_id}: curl rc={rc} http={code}")


async def snapshot_vm(schedule: dict, workspace: str, previous: Optional[dict], op: OperationHandle) -> dict:
    vm_id = schedule.get("options", {}).get("vm_id")
    if not vm_id:
        raise RuntimeError("VM schedule missing options.vm_id")
    disk_path = _vm_disk_path(vm_id)
    if not disk_path:
        raise RuntimeError(f"VM disk not found for {vm_id}")
    # Quiesce
    try:
        await stop_vm(vm_id, op)
        await asyncio.sleep(1)
    except Exception:
        logger.warning("Could not stop VM %s, continuing with copy", vm_id, exc_info=True)

    dest_dir = Path(workspace) / "disks"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / f"{safe_name(vm_id)}.qcow2"
    # Copy via rsync for hardlink support
    rc, out, err = await run(["rsync", "-aH", "--numeric-ids", str(disk_path), str(dest_file)], op=op, capture=True)
    text = out + err
    if rc != 0:
        # try restart before raising
        try:
            await start_vm(vm_id, op)
        except Exception as e:
            logger.warning("Could not restart VM %s after failed copy: %s", vm_id, e, exc_info=True)
        raise RuntimeError(f"VM disk copy failed for {vm_id}: {text.decode(errors='replace')[-300:]}")

    size = dest_file.stat().st_size
    # Restart
    try:
        await start_vm(vm_id, op)
    except Exception:
        logger.warning("Could not start VM %s after backup", vm_id, exc_info=True)

    return {
        "vm_id": vm_id,
        "disk": str(dest_file),
        "size_bytes": size,
        "stats": {"size_bytes": size, "bytes_copied": size, "files_total": 1},
    }


async def restore_vm(schedule: dict, gen_dir: str, op: OperationHandle) -> dict:
    vm_id = schedule.get("options", {}).get("vm_id")
    if not vm_id:
        raise RuntimeError("VM schedule missing options.vm_id")
    disk_src = Path(gen_dir) / "disks" / f"{safe_name(vm_id)}.qcow2"
    if not disk_src.exists():
        raise RuntimeError(f"Backup disk not found for {vm_id}")
    disk_dst = _vm_disk_path(vm_id)
    if not disk_dst:
        raise RuntimeError(f"VM disk path not found for {vm_id}")
    # Stop VM before restore
    await stop_vm(vm_id, op)
    await asyncio.sleep(1)
    # Copy back
    rc, out, err = await run(["rsync", "-aH", "--numeric-ids", str(disk_src), str(disk_dst)], op=op, capture=True)
    text = out + err
    if rc != 0:
        await start_vm(vm_id, op)
        raise RuntimeError(f"VM disk restore failed for {vm_id}: {text.decode(errors='replace')[-300:]}")
    # Register disk back in VMM – for now we assume the VM record points to the same path.
    await start_vm(vm_id, op)
    return {"vm_id": vm_id, "restored": True}