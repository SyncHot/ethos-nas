"""EthOS NAS — Storage Management Router

REST:
- GET  /api/storage/disks      — physical disks (lsblk + SMART)
- GET  /api/storage/partitions — mounted partitions
- GET  /api/storage/usb        — USB storage devices (+ mountable partitions,
                                  supported filesystems for format ops)
- POST /api/storage/usb/mount    — persistent mount (fstab, nofail)
- POST /api/storage/usb/unmount  — unmount + remove fstab entry (permanent)
- POST /api/storage/usb/relabel          — change volume label (no reformat)
- POST /api/storage/usb/format           — reformat a partition/disk unit
- POST /api/storage/usb/partition        — add a partition in free space
- POST /api/storage/usb/delete-partition — delete a partition
- POST /api/storage/usb/init             — wipe disk + single full volume
- GET  /api/storage/shares               — shared folders with usage + quota (admin)
- PUT  /api/storage/shares/quota         — set/clear a shared folder quota (admin)
- POST /api/storage/raid                 — create a RAID1 array (admin, via ethos-raid helper)
- POST /api/storage/raid/stop            — stop/delete a RAID array (admin)
- GET  /api/storage/raid/{md}            — array detail with per-member health (admin)
"""

import asyncio
import json
import logging
import os
import subprocess
from typing import Optional

import psutil
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import path_scope, raid_service, snapshot_service, storage_quota, zfs_service, btrfs_maintenance

logger = logging.getLogger("ethos-nas.routers.storage")
router = APIRouter()


class ShareQuotaRequest(BaseModel):
    """Body of PUT /shares/quota — ``limit_bytes`` 0 clears the limit."""

    key: str = Field(min_length=1, max_length=512)
    limit_bytes: int = Field(ge=0)


class RaidCreateRequest(BaseModel):
    """Body of POST /raid — RAID1 only (RAID5/6 need a product decision)."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)
    disks: list[str] = Field(min_length=2, max_length=15)


class RaidStopRequest(BaseModel):
    """Body of POST /raid/stop."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)


class RaidRemoveRequest(BaseModel):
    """Body of POST /raid/remove — remove a faulty member from an array."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)
    disk: str = Field(min_length=1, max_length=256)


class RaidAddRequest(BaseModel):
    """Body of POST /raid/add — add a disk to an existing array."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)
    disks: list[str] = Field(min_length=1)


class RaidGrowRequest(BaseModel):
    """Body of POST /raid/grow — grow/reshape a RAID array."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)
    level: int = Field(ge=1)
    raid_devices: int = Field(ge=1)


class RaidSpareRequest(BaseModel):
    """Body of POST /raid/spare — assign hot spare disks to an array."""

    model_config = {"extra": "forbid"}
    md: str = Field(min_length=2, max_length=16)
    disks: list[str] = Field(default_factory=list)


class ZfsDatasetCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1, max_length=256)
    mountpoint: Optional[str] = None


class ZfsDatasetDestroyRequest(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1, max_length=256)
    recursive: bool = True


class ZfsSendRequest(BaseModel):
    model_config = {"extra": "forbid"}
    dataset: str = Field(min_length=1, max_length=256)
    snapshot: str = Field(min_length=1, max_length=256)
    target_host: str = Field(min_length=1, max_length=256)
    target_dataset: str = Field(min_length=1, max_length=256)


class ZfsRecvRequest(BaseModel):
    model_config = {"extra": "forbid"}
    dataset: str = Field(min_length=1, max_length=256)
    snapshot: str = Field(min_length=1, max_length=256)
    source_host: str = Field(min_length=1, max_length=256)


def _fmt_bytes(b: int) -> str:
    """Format bytes to human-readable string."""
    if b <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b //= 1024
    return f"{b} PB"


def _run(cmd: list[str], timeout: int = 8) -> Optional[str]:
    """Run a command and return stdout, or None on error."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.stdout if result.returncode == 0 else None
    except Exception:
        return None


def _lsblk() -> list[dict]:
    """Parse lsblk --json output into a list of disk dicts."""
    out = _run(
        ["lsblk", "--json", "--bytes", "--output", "NAME,SIZE,TYPE,MOUNTPOINT,FSTYPE,LABEL,MODEL,VENDOR,TRAN,ROTA"]
    )
    if not out:
        return []
    try:
        data = json.loads(out)
        disks = []
        for dev in data.get("blockdevices", []):
            if dev.get("type") != "disk":
                continue
            size = int(dev.get("size", 0) or 0)
            kids = [c for c in (dev.get("children") or []) if c]
            # A disk node carries no fstype/mountpoint of its own — those live
            # on its partitions. When a disk is a single volume (the common
            # case) surface the child's values so the table is actually useful.
            fstype = dev.get("fstype") or ""
            mount = dev.get("mountpoint") or ""
            label = dev.get("label") or ""
            if not (fstype or mount or label) and len(kids) == 1:
                kid = kids[0]
                fstype = kid.get("fstype") or ""
                mount = kid.get("mountpoint") or ""
                label = kid.get("label") or ""
            disks.append(
                {
                    "name": f"/dev/{dev['name']}",
                    "model": (dev.get("model") or dev.get("vendor") or "").strip(),
                    "size_bytes": size,
                    "size_human": _fmt_bytes(size),
                    "transport": dev.get("tran") or "unknown",
                    # USB-SATA bridges report rota=0 even for spinning disks, which
                    # made 5 TB HDDs show up as "SSD". ROTA is only trustworthy on
                    # direct links; over USB the answer is "unknown" (null).
                    "rotational": (str(dev.get("rota", "1")) == "1") if (dev.get("tran") or "") != "usb" else None,
                    "filesystem": fstype,
                    "mountpoint": mount,
                    "label": label,
                    "partitions": len(kids),
                    # No health claim here: SMART needs root/smartctl and lives in
                    # the SMART Health app. Reporting a hard-coded True painted a
                    # green "Healthy" badge on every disk, including failing ones.
                    "smart": None,
                }
            )
        return disks
    except (json.JSONDecodeError, KeyError):
        return []


def _usb_devices() -> list[dict]:
    """Return USB storage devices with their mountable partitions.

    Delegates to usb_mount_service for partition-level detail (fstype,
    stable identifiers, current mount state, managed fstab entries).
    """
    from backend.services import usb_mount_service

    devices = []
    for dev in usb_mount_service.list_usb_devices():
        partitions = dev["partitions"]
        # Disk-level convenience field: first mounted partition's mountpoint.
        mp = next((p["mountpoint"] for p in partitions if p["mounted"]), "")
        devices.append(
            {
                "name": dev["device"],
                "model": dev["model"],
                "label": dev["label"],
                "size_bytes": dev["size_bytes"],
                "size_human": _fmt_bytes(dev["size_bytes"]),
                "mountpoint": mp,
                "partitions": partitions,
            }
        )
    return devices


@router.get("/disks")
async def get_disks() -> dict:
    """List physical block devices with size and transport info."""
    disks = await asyncio.to_thread(_lsblk)
    return {"disks": disks, "total": len(disks)}


def _partitions_sync() -> list[dict]:
    """Mounted partitions + usage (blocking — always called in a thread).

    psutil.disk_usage() stats every mountpoint, and on a stale NFS/CIFS mount
    that can hang for seconds. Running it inline in the endpoint froze the whole
    event loop (every other API call stalled with it).
    """
    parts = []
    for p in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(p.mountpoint)
            parts.append(
                {
                    "device": p.device,
                    "mountpoint": p.mountpoint,
                    "fstype": p.fstype,
                    "total": usage.total,
                    "used": usage.used,
                    "free": usage.free,
                    "percent": usage.percent,
                    "total_human": _fmt_bytes(usage.total),
                    "used_human": _fmt_bytes(usage.used),
                    "free_human": _fmt_bytes(usage.free),
                }
            )
        except (PermissionError, OSError):
            pass  # intentional: a failure here must not break the caller
    return parts


@router.get("/partitions")
async def get_partitions() -> dict:
    """List mounted partitions with usage stats via psutil."""
    parts = await asyncio.to_thread(_partitions_sync)
    return {"partitions": parts, "total": len(parts)}


@router.get("/usb")
async def get_usb_devices() -> dict:
    """List connected USB storage devices with mountable partitions."""
    from backend.services import usb_mount_service, usb_partition_service

    try:
        devices = await asyncio.to_thread(_usb_devices)
        filesystems = await asyncio.to_thread(usb_partition_service.supported_filesystems)
        missing = await asyncio.to_thread(usb_partition_service.missing_filesystems)
    except Exception as exc:  # noqa: BLE001 — surface a clean error to the UI
        logger.warning("USB device listing failed: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))
    remembered = await asyncio.to_thread(usb_mount_service.list_registry_volumes)
    return {
        "usb_devices": devices,
        "total": len(devices),
        "supported_filesystems": filesystems,
        # Filesystems whose mkfs tool is absent on this host, with the apt
        # package to install. Additive — `supported_filesystems` shape is
        # unchanged for existing clients (#402).
        "missing_filesystems": missing,
        # Remembered volumes (including disconnected/ejected ones) so the
        # Storage UI can show "disk absent"/"ejected" states next to the
        # connected disks instead of silently hiding the mount path.
        "remembered_volumes": remembered,
    }


class UsbMountRequest(BaseModel):
    device: str  # e.g. "/dev/sdb1"
    folder: Optional[str] = None  # optional mount folder name under /mnt (mount only)


class UsbBackupRequest(BaseModel):
    device: str  # e.g. "/dev/sdb1"
    source: str  # path to backup from
    name: Optional[str] = None  # optional job name


@router.post("/usb/mount", dependencies=[Depends(require_admin)])
async def mount_usb_device(req: UsbMountRequest) -> dict:
    """Persistently mount a USB partition (fstab entry with nofail).

    The drive will be mounted automatically on every boot; if it is
    disconnected at boot time the system still starts normally.
    """
    from backend.services import usb_mount_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(usb_mount_service.mount_usb, req.device, req.folder)
    except usb_mount_service.UsbMountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("USB mount failed for %s", req.device)
        emit_event("error", "USB mount failed", f"{req.device}: {exc}", source="storage")
        raise HTTPException(status_code=500, detail=f"Mount failed: {exc}")

    emit_event(
        "success",
        "USB drive mounted",
        f"{result['device']} → {result['mountpoint']} (persistent, nofail)",
        source="storage",
    )
    return result


class UsbForgetRequest(BaseModel):
    device: Optional[str] = None
    key: Optional[str] = None
    mountpoint: Optional[str] = None


@router.post("/usb/forget", dependencies=[Depends(require_admin)])
async def forget_usb_device(req: UsbForgetRequest) -> dict:
    """Forget a volume: remove its fstab entries and remembered path.

    Accepts a device (connected disk), or key+mountpoint for a disconnected /
    forgotten placeholder entry shown in the Storage UI.
    """
    from backend.services import usb_mount_service
    from backend.services.notifications_service import emit_event

    if not req.device and not req.key and not req.mountpoint:
        raise HTTPException(status_code=400, detail="device, key or mountpoint is required")
    try:
        if req.device:
            result = await asyncio.to_thread(usb_mount_service.forget_usb, req.device)
        else:
            result = await asyncio.to_thread(
                usb_mount_service.forget_volume,
                req.key or "",
                req.mountpoint or "",
                "",
            )
    except usb_mount_service.UsbMountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("USB forget failed for %s", req.device or req.key)
        emit_event("error", "USB forget failed", f"{req.device or req.key}: {exc}", source="storage")
        raise HTTPException(status_code=500, detail=f"Forget failed: {exc}")
    emit_event("success", "USB volume forgotten", f"{result.get('device') or result.get('forgotten') or 'volume'} ({result.get('mountpoint') or 'no path'})", source="storage")
    return result


@router.post("/usb/unmount", dependencies=[Depends(require_admin)])
async def unmount_usb_device(req: UsbMountRequest) -> dict:
    """Unmount a USB partition and remove its fstab entries (permanent).

    The drive will not be mounted automatically on the next boot.
    """
    from backend.services import usb_mount_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(usb_mount_service.unmount_usb, req.device)
    except usb_mount_service.UsbMountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("USB unmount failed for %s", req.device)
        emit_event("error", "USB unmount failed", f"{req.device}: {exc}", source="storage")
        raise HTTPException(status_code=500, detail=f"Unmount failed: {exc}")

    msg = result["device"]
    if result["was_mounted"]:
        msg += f" (was at {result['mountpoint']})"
    removed = result["fstab_entries_removed"]
    if removed:
        msg += f", removed {removed} fstab entr{'y' if removed == 1 else 'ies'}"
    emit_event("success", "USB drive unmounted", f"{msg} — will not auto-mount on reboot", source="storage")
    return result


@router.post("/usb/backup", dependencies=[Depends(require_admin)])
async def backup_to_usb(req: UsbBackupRequest) -> dict:
    """One-touch backup to a mounted USB partition."""
    from backend.services import usb_mount_service, backup_jobs, backup_store
    from backend.services.notifications_service import emit_event
    from backend.services.path_scope import sanitize

    try:
        info = usb_mount_service._resolve_device(req.device)
    except usb_mount_service.UsbMountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    mountpoint = info.get("mountpoint")
    if not mountpoint:
        raise HTTPException(status_code=400, detail=f"Device {req.device} is not mounted")
    try:
        source = sanitize(req.source)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid source path: {exc}")
    if not os.path.isdir(source):
        raise HTTPException(status_code=400, detail=f"Source path not found or not a directory: {source}")
    dest_base = os.path.join(mountpoint, "backup")
    os.makedirs(dest_base, exist_ok=True)
    schedule_id = backup_store.new_id()
    name = req.name or f"USB backup {info['name']}"
    schedule = {
        "id": schedule_id,
        "name": name,
        "source": source,
        "destination": dest_base,
        "type": "folder",
        "enabled": False,
        "cron": "@once",
        "options": {},
        "retention": {"keep_last": 1, "keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0},
        "verify_after_run": True,
        "skip_if_missing": False,
    }
    err = backup_store.validate_schedule(schedule)
    if err:
        raise HTTPException(status_code=400, detail=err)
    op = backup_jobs.submit(schedule, "backup", "manual")
    emit_event("info", "USB backup started", f"{source} → {dest_base}", source="backup")
    return {"ok": True, "op_id": op.op_id, "schedule_id": schedule_id, "mountpoint": mountpoint}


class UsbFormatRequest(BaseModel):
    device: str
    fstype: str = "ext4"
    label: str = ""


class UsbPartitionRequest(BaseModel):
    device: str  # the whole disk, e.g. /dev/sdb
    size_gb: Optional[float] = None  # None = all remaining free space
    fstype: str = "ext4"
    label: str = ""
    auto_mount: bool = True


class UsbDeviceRequest(BaseModel):
    device: str


def _usb_partition_error(kind: str, req_device: str, exc: Exception) -> HTTPException:
    from backend.services import usb_partition_service

    if isinstance(exc, usb_partition_service.UsbMountError):
        return HTTPException(status_code=400, detail=str(exc))
    logger.exception("USB %s failed for %s", kind, req_device)
    from backend.services.notifications_service import emit_event

    emit_event("error", f"USB {kind} failed", f"{req_device}: {exc}", source="storage")
    return HTTPException(status_code=500, detail=f"{kind.capitalize()} failed: {exc}")


@router.post("/usb/format", dependencies=[Depends(require_admin)])
async def format_usb_device(req: UsbFormatRequest) -> dict:
    """Reformat a USB partition (or whole-disk unit) with the given filesystem.

    If the volume was mounted it is unmounted, reformatted and remounted —
    its persistent fstab entry survives. All existing data is destroyed.
    """
    from backend.services import usb_partition_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(
            usb_partition_service.format_usb,
            req.device,
            req.fstype,
            req.label,
        )
    except Exception as exc:  # noqa: BLE001
        raise _usb_partition_error("format", req.device, exc)

    msg = f"{result['device']} → {req.fstype}"
    if result.get("label"):
        msg += f" (label: {result['label']})"
    if result.get("mountpoint"):
        msg += f", remounted at {result['mountpoint']}"
    emit_event("success", "USB drive formatted", msg, source="storage")
    return result


class UsbRelabelRequest(BaseModel):
    device: str
    label: str = ""


@router.post("/usb/relabel", dependencies=[Depends(require_admin)])
async def relabel_usb_device(req: UsbRelabelRequest) -> dict:
    """Change a USB partition's volume label without reformatting.

    No data is touched. If the volume is mounted it is briefly unmounted and
    remounted at the same mount point; its fstab entry (keyed on PARTUUID/UUID)
    survives unchanged.
    """
    from backend.services import usb_partition_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(usb_partition_service.relabel_usb, req.device, req.label)
    except Exception as exc:
        raise _usb_partition_error("relabel", req.device, exc)

    msg = f"{result['device']}: {result['old_label'] or '(no label)'} → {result['new_label']}"
    emit_event("success", "USB drive renamed", msg, source="storage")
    return result


@router.post("/usb/partition", dependencies=[Depends(require_admin)])
async def create_usb_partition(req: UsbPartitionRequest) -> dict:
    """Create a new partition in the trailing free space of a USB disk.

    The partition is formatted with `fstype` and, by default, gets a
    persistent mount (fstab, nofail). On a raw stick without a partition
    table a GPT is created first, discarding any whole-disk layout.
    """
    from backend.services import usb_partition_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(
            usb_partition_service.create_partition,
            req.device,
            req.size_gb,
            req.fstype,
            req.label,
            req.auto_mount,
        )
    except Exception as exc:  # noqa: BLE001
        raise _usb_partition_error("partition", req.device, exc)

    msg = f"{result['fstype']} partition {result['partition']} on {result['disk']}"
    if result.get("mountpoint"):
        msg += f", mounted at {result['mountpoint']} (persistent)"
    emit_event("success", "USB partition created", msg, source="storage")
    return result


@router.post("/usb/delete-partition", dependencies=[Depends(require_admin)])
async def delete_usb_partition(req: UsbDeviceRequest) -> dict:
    """Delete a USB partition (unmounts it and removes its fstab entries)."""
    from backend.services import usb_partition_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(
            usb_partition_service.delete_partition,
            req.device,
        )
    except Exception as exc:  # noqa: BLE001
        raise _usb_partition_error("delete-partition", req.device, exc)

    emit_event(
        "success", "USB partition deleted", f"{result['device']} removed from {result['disk']}", source="storage"
    )
    return result


@router.post("/usb/init", dependencies=[Depends(require_admin)])
async def initialize_usb_disk(req: UsbPartitionRequest) -> dict:
    """Wipe every partition on a USB disk and recreate one full-size volume.

    Destructive "Initialize": all data on the disk is destroyed, a fresh GPT
    table is written, and a single partition spanning the whole disk is
    formatted (and by default mounted persistently).
    """
    from backend.services import usb_partition_service
    from backend.services.notifications_service import emit_event

    try:
        result = await asyncio.to_thread(
            usb_partition_service.initialize_disk,
            req.device,
            req.fstype,
            req.label,
            req.auto_mount,
        )
    except Exception as exc:  # noqa: BLE001
        raise _usb_partition_error("init", req.device, exc)

    msg = f"{result['disk']} re-initialized as {result['fstype']}"
    if result.get("mountpoint"):
        msg += f", mounted at {result['mountpoint']} (persistent)"
    emit_event("success", "USB disk initialized", msg, source="storage")
    return result


# ════════════════════════════════════════════════════════════════════════════
# Snapshots (btrfs/zfs) — #144. Admin-only; the service refuses anything that
# is not a mounted btrfs/zfs volume (AC #3).
# ════════════════════════════════════════════════════════════════════════════


class SnapshotRestoreRequest(BaseModel):
    mountpoint: str
    snapshot: str
    paths: list[str]
    dest: str


class SnapshotRollbackRequest(BaseModel):
    mountpoint: str
    snapshot: str
    confirm: bool = False


def _snapshot_http_error(exc: snapshot_service.SnapshotError) -> HTTPException:
    logger.error("Snapshot operation failed: %s", exc.message)
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("/snapshots", dependencies=[Depends(require_admin)])
async def list_snapshot_volumes() -> dict:
    """Mounted btrfs/zfs volumes that can be snapshotted (#144)."""
    return {"volumes": await asyncio.to_thread(snapshot_service.list_volumes)}


@router.get("/snapshots/items", dependencies=[Depends(require_admin)])
async def list_snapshot_items(mountpoint: str) -> dict:
    """Snapshots/subvolumes of one mounted btrfs/zfs volume."""
    try:
        items = await asyncio.to_thread(snapshot_service.list_snapshots, mountpoint)
    except snapshot_service.SnapshotError as exc:
        raise _snapshot_http_error(exc) from None
    return {"snapshots": items}


@router.get("/snapshots/browse", dependencies=[Depends(require_admin)])
async def browse_snapshot_items(mountpoint: str, snapshot: str, path: str = "") -> dict:
    """Read-only file listing inside a snapshot (restore preview)."""
    try:
        result = await asyncio.to_thread(snapshot_service.browse_snapshot, mountpoint, snapshot, path)
    except snapshot_service.SnapshotError as exc:
        raise _snapshot_http_error(exc) from None
    return result


@router.post("/snapshots/restore", dependencies=[Depends(require_admin)])
async def restore_from_snapshot(req: SnapshotRestoreRequest, request: Request) -> dict:
    """Start a background file-level restore from a snapshot (#144 AC #2).

    Returns {op_id} — poll GET /api/storage/snapshots/ops/{op_id} for progress
    (the UI drives core/progress.js with it).
    """
    dest = path_scope.sanitize(req.dest)  # admin scope check before the worker starts
    try:
        op_id = await snapshot_service.start_restore(req.mountpoint, req.snapshot, req.paths, dest)
    except snapshot_service.SnapshotError as exc:
        raise _snapshot_http_error(exc) from None
    actor = getattr(request.state, "current_user", {}) or {}
    logger.info(
        "Snapshot restore requested by %s: %s@%s → %s (%d paths)",
        actor.get("username", "?"),
        req.mountpoint,
        req.snapshot,
        dest,
        len(req.paths),
    )
    return {"op_id": op_id}


@router.get("/snapshots/ops/{op_id}", dependencies=[Depends(require_admin)])
async def get_snapshot_restore_op(op_id: str) -> dict:
    """Progress snapshot of a snapshot restore (same shape as file ops)."""
    op = snapshot_service.get_restore_op(op_id)
    if not op:
        raise HTTPException(status_code=404, detail="Unknown operation")
    return op


@router.post("/snapshots/rollback", dependencies=[Depends(require_admin)])
async def rollback_to_snapshot(req: SnapshotRollbackRequest, request: Request) -> dict:
    """Roll a btrfs/zfs volume back to a snapshot — confirm required, audited."""
    actor = getattr(request.state, "current_user", {}) or {}
    try:
        result = await asyncio.to_thread(
            snapshot_service.rollback,
            req.mountpoint,
            req.snapshot,
            req.confirm,
            actor.get("username", ""),
        )
    except snapshot_service.SnapshotError as exc:
        raise _snapshot_http_error(exc) from None
    return result


# ── ZFS deep management (#656) ───────────────────────────────────────────────
# Admin-only endpoints for dataset CRUD, pool/dataset stats and send/recv
# replication. All commands go through zfs_service with argument-list subprocesses.


def _zfs_http_error(exc: zfs_service.ZfsError) -> HTTPException:
    logger.error("ZFS operation failed: %s", exc.message)
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("/zfs/pools", dependencies=[Depends(require_admin)])
async def list_zfs_pools() -> dict:
    """List ZFS pools with health and size stats."""
    pools = await asyncio.to_thread(zfs_service.list_pools)
    return {"pools": pools}


@router.get("/zfs/datasets", dependencies=[Depends(require_admin)])
async def list_zfs_datasets(pool: Optional[str] = None) -> dict:
    """List ZFS datasets with compression/dedup stats."""
    datasets = await asyncio.to_thread(zfs_service.list_datasets, pool)
    return {"datasets": datasets}


@router.get("/zfs/pool/{pool_name}/stats", dependencies=[Depends(require_admin)])
async def get_zfs_pool_stats(pool_name: str) -> dict:
    """Return pool feature stats: compression, autoexpand, dedup."""
    stats = await asyncio.to_thread(zfs_service.get_pool_stats, pool_name)
    return {"stats": stats}


@router.post("/zfs/datasets/create", dependencies=[Depends(require_admin)])
async def create_zfs_dataset(req: ZfsDatasetCreateRequest) -> dict:
    """Create a ZFS dataset (admin-only)."""
    try:
        result = await asyncio.to_thread(zfs_service.create_dataset, req.name, req.mountpoint)
    except zfs_service.ZfsError as exc:
        raise _zfs_http_error(exc) from None
    from backend.services.notifications_service import emit_event

    emit_event("success", "ZFS dataset created", f"{req.name}", source="storage")
    return result


@router.post("/zfs/datasets/destroy", dependencies=[Depends(require_admin)])
async def destroy_zfs_dataset(req: ZfsDatasetDestroyRequest) -> dict:
    """Destroy a ZFS dataset (admin-only)."""
    try:
        result = await asyncio.to_thread(zfs_service.destroy_dataset, req.name, req.recursive)
    except zfs_service.ZfsError as exc:
        raise _zfs_http_error(exc) from None
    from backend.services.notifications_service import emit_event

    emit_event("success", "ZFS dataset destroyed", f"{req.name}", source="storage")
    return result


@router.post("/zfs/send", dependencies=[Depends(require_admin)])
async def zfs_send_snapshot(req: ZfsSendRequest) -> dict:
    """Send a ZFS snapshot to a remote host via SSH (admin-only)."""
    try:
        result = await asyncio.to_thread(
            zfs_service.send_snapshot, req.dataset, req.snapshot, req.target_host, req.target_dataset
        )
    except zfs_service.ZfsError as exc:
        raise _zfs_http_error(exc) from None
    from backend.services.notifications_service import emit_event

    emit_event(
        "success",
        "ZFS send completed",
        f"{req.dataset}@{req.snapshot} → {req.target_host}:{req.target_dataset}",
        source="storage",
    )
    return result


@router.post("/zfs/recv", dependencies=[Depends(require_admin)])
async def zfs_recv_snapshot(req: ZfsRecvRequest) -> dict:
    """Receive a ZFS snapshot from a remote host via SSH (admin-only)."""
    try:
        result = await asyncio.to_thread(zfs_service.recv_snapshot, req.dataset, req.snapshot, req.source_host)
    except zfs_service.ZfsError as exc:
        raise _zfs_http_error(exc) from None
    from backend.services.notifications_service import emit_event

    emit_event("success", "ZFS recv completed", f"{req.source_host}:{req.dataset}@{req.snapshot}", source="storage")
    return result


# ── Shared-folder quotas (#451) ─────────────────────────────────────────────
# A shared folder is a top-level directory under /mnt or /media. Both routes
# are admin-only: the usage figure is a directory walk whose cost grows with
# the share size, and only admins manage limits (same posture as the Users
# quota surface). Enforcement lives in services/storage_quota.py and fires on
# upload/copy/move — these endpoints only read and set the policy.


@router.get("/shares", dependencies=[Depends(require_admin)])
async def list_shared_folders() -> dict:
    """Every shared folder with used bytes, quota limit and percent (#451)."""
    try:
        shares = await asyncio.to_thread(storage_quota.list_shares)
        return {"shares": shares}
    except Exception:  # noqa: BLE001 — never leak walk internals to the client
        logger.error("Failed to list shared folders", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list shared folders") from None


@router.put("/shares/quota", dependencies=[Depends(require_admin)])
async def set_shared_folder_quota(req: ShareQuotaRequest, request: Request) -> dict:
    """Set (or clear with 0) the quota of one shared folder. Returns stored bytes."""
    actor = getattr(request.state, "current_user", {}) or {}
    try:
        stored = storage_quota.set_quota(req.key, req.limit_bytes, actor=actor.get("username", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"key": req.key, "limit_bytes": stored}


# ── RAID1 array lifecycle (#516) ─────────────────────────────────────────────
# All writes go through the argument-free root helper /usr/local/bin/ethos-raid
# (issue #515): JSON request on stdin, argument-list subprocess, no shell.
# The helper re-validates every md/disk path; these endpoints pre-validate for
# clean 4xx responses and stay admin-only.


def _raid_http_error(exc: raid_service.RaidHelperError) -> HTTPException:
    """Map a helper failure onto the API error contract."""
    if exc.code == 3:
        return HTTPException(status_code=404, detail=str(exc))
    if exc.code == 5:
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=502, detail=f"RAID helper failed: {exc}")


@router.post("/raid", dependencies=[Depends(require_admin)])
async def raid_create(req: RaidCreateRequest) -> dict:
    """Create a RAID1 array from the given disks (admin-only)."""
    try:
        result = await asyncio.to_thread(raid_service.create_raid1, req.md, req.disks)
    except ValueError as exc:
        from backend.services.notifications_service import emit_event

        emit_event("error", "RAID create failed", f"{req.md}: {exc}", source="storage")
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        from backend.services.notifications_service import emit_event

        emit_event("error", "RAID create failed", f"{req.md}: {exc}", source="storage")
        raise _raid_http_error(exc) from None
    return {"ok": True, "md": result.get("md"), "disks": req.disks}


@router.post("/raid/stop", dependencies=[Depends(require_admin)])
async def raid_stop(req: RaidStopRequest) -> dict:
    """Stop (delete) a RAID array (admin-only)."""
    try:
        result = await asyncio.to_thread(raid_service.stop_array, req.md)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None
    return {"ok": True, "md": result.get("md")}


@router.post("/raid/remove", dependencies=[Depends(require_admin)])
async def raid_remove(req: RaidRemoveRequest) -> dict:
    """Remove a faulty member from a RAID array (admin-only)."""
    try:
        result = await asyncio.to_thread(raid_service.remove_member, req.md, [req.disk])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None
    return {"ok": True, "md": req.md, "disk": req.disk}


@router.post("/raid/add", dependencies=[Depends(require_admin)])
async def raid_add(req: RaidAddRequest) -> dict:
    """Add disks to an existing RAID array (admin-only)."""
    try:
        result = await asyncio.to_thread(raid_service.add_member, req.md, req.disks)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None
    return {"ok": True, "md": req.md, "disks": req.disks}


@router.post("/raid/grow", dependencies=[Depends(require_admin)])
async def raid_grow(req: RaidGrowRequest) -> dict:
    """Grow/reshape a RAID array (admin-only)."""
    try:
        result = await asyncio.to_thread(raid_service.grow_raid, req.md, req.level, req.raid_devices)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None
    return {"ok": True, "md": req.md, "level": req.level, "raid_devices": req.raid_devices}


@router.get("/raid/{md}", dependencies=[Depends(require_admin)])
async def raid_detail(md: str) -> dict:
    """Array detail with per-member health via ``mdadm --detail`` (admin-only)."""
    try:
        return await asyncio.to_thread(raid_service.array_detail, md)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None


@router.get("/raid/scrub", dependencies=[Depends(require_admin)])
async def raid_scrub_status() -> dict:
    """Return last scrub results per array."""
    results = await asyncio.to_thread(raid_service.get_scrub_results)
    return {"arrays": results}


@router.post("/raid/{md}/scrub", dependencies=[Depends(require_admin)])
async def raid_scrub_start(md: str) -> dict:
    """Manually start a scrub for one array."""
    try:
        res = await asyncio.to_thread(raid_service.start_scrub, md)
        return {"ok": True, "md": md, "result": res}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except raid_service.RaidHelperError as exc:
        raise _raid_http_error(exc) from None


@router.get("/raid/{md}/spare", dependencies=[Depends(require_admin)])
async def raid_spare_get(md: str) -> dict:
    """Return assigned hot spare disks for an array."""
    try:
        disks = await asyncio.to_thread(raid_service.get_spare_assignments, md)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"md": md, "spares": disks}


@router.post("/raid/spare", dependencies=[Depends(require_admin)])
async def raid_spare_set(req: RaidSpareRequest) -> dict:
    """Assign hot spare disks to an array."""
    try:
        disks = await asyncio.to_thread(raid_service.set_spare_assignments, req.md, req.disks)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"md": req.md, "spares": disks}


@router.get("/btrfs/pools", dependencies=[Depends(require_admin)])
async def btrfs_pools() -> dict:
    """List btrfs pools with usage and maintenance status."""
    pools = await asyncio.to_thread(btrfs_maintenance.list_pools)
    return {"pools": pools}


@router.get("/btrfs/maintenance/schedule", dependencies=[Depends(require_admin)])
async def btrfs_schedule_get() -> dict:
    """Get btrfs maintenance schedule."""
    sched = await asyncio.to_thread(btrfs_maintenance.get_schedule)
    return {"schedule": sched}


class BtrfsScheduleRequest(BaseModel):
    enabled: bool
    cron: str = Field(min_length=1, max_length=64)


@router.post("/btrfs/maintenance/schedule", dependencies=[Depends(require_admin)])
async def btrfs_schedule_set(req: BtrfsScheduleRequest) -> dict:
    """Update btrfs maintenance schedule."""
    sched = await asyncio.to_thread(btrfs_maintenance.set_schedule, req.enabled, req.cron)
    return {"schedule": sched}


@router.post("/btrfs/pools/{pool_id}/scrub", dependencies=[Depends(require_admin)])
async def btrfs_scrub_start(pool_id: str) -> dict:
    """Start btrfs scrub for a pool."""
    try:
        res = await asyncio.to_thread(btrfs_maintenance.start_scrub, pool_id)
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@router.post("/btrfs/pools/{pool_id}/scrub/poll", dependencies=[Depends(require_admin)])
async def btrfs_scrub_poll(pool_id: str) -> dict:
    """Poll btrfs scrub status."""
    try:
        res = await asyncio.to_thread(btrfs_maintenance.poll_scrub, pool_id)
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@router.post("/btrfs/pools/{pool_id}/balance", dependencies=[Depends(require_admin)])
async def btrfs_balance_start(pool_id: str) -> dict:
    """Start btrfs balance for a pool."""
    try:
        res = await asyncio.to_thread(btrfs_maintenance.start_balance, pool_id)
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@router.post("/btrfs/scrub/all", dependencies=[Depends(require_admin)])
async def btrfs_scrub_all() -> dict:
    """Start scrub for all btrfs pools."""
    try:
        summary = await asyncio.to_thread(btrfs_maintenance.scrub_all_pools)
        return {"ok": True, "summary": summary}
    except Exception as exc:
        logger.error("btrfs scrub all failed", exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc)) from None
