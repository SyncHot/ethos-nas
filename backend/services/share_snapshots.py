"""EthOS NAS — point-in-time snapshots of shared folders (ethos-os-release#59).

A *share* here is a top-level folder under the shared roots (``/mnt``,
``/media``) — the same surface the Storage app's Shares tab lists through
:mod:`backend.services.storage_quota` (key ``<root-name>/<folder>``).

Two snapshot backends, chosen per share at creation time:

- **btrfs** — when the share directory is the root of a btrfs subvolume,
  ``btrfs subvolume snapshot -r`` gives a true point-in-time copy (survives
  both deletion *and* in-place modification).
- **hardlink** (fallback, any filesystem) — a tree of hardlinks under
  ``<share>/.ethos-snapshots/<id>/``. Hardlinks survive deletion of the
  original file (the inode stays reachable), so ransomware-style *deletion*
  is recoverable; in-place modification rewrites the shared inode and is
  **not** reversible with this backend. This is the documented safe default:
  no new dependencies, works on ext4 and every other filesystem.

Snapshots are stored inside the share itself (``.ethos-snapshots`` — hidden
from Samba clients by the default ``hide dot files``), never cross a
filesystem boundary, and the walk prunes ``.ethos-snapshots`` so snapshots
never snapshot themselves.

State lives in ``<DATA_DIR>/share_snapshots.json`` through
:mod:`backend.services.json_store` (snapshots + schedule/retention policy).
The optional schedule is an in-process cron loop modelled on
:mod:`backend.services.backup_scheduler`; every run reports through the
Notification Center (:func:`backend.services.notifications_service.emit_event`).

Hard rules honoured: argument lists only (never ``shell=True``), every
failure path logs, no secrets in logs.
"""

import asyncio
import logging
import os
import shutil
import stat
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.config import settings
from backend.services import audit_service, cron_utils, json_store, storage_quota
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.share_snapshots")

MOUNTS_PATH = "/proc/mounts"  # overridable for tests
SNAP_DIR_NAME = ".ethos-snapshots"
MAX_FILES_PER_SNAPSHOT = 200_000  # refuse runaway trees instead of hanging
_scheduler_task: Optional[asyncio.Task] = None
_last_fired_minute: str = ""


class SnapshotError(Exception):
    """User-facing error carrying an HTTP status for the router."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a command (argument list only). Module-level so tests can fake btrfs."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ── state store ────────────────────────────────────────────────────────────


def _default_state() -> dict:
    return {
        "snapshots": [],
        "schedule": {"enabled": False, "cron": "0 3 * * *", "keep_count": 7, "keep_days": 0},
    }


def _store():
    return json_store.get(settings.DATA_DIR / "share_snapshots.json", _default_state, version=1)


# ── schedule ───────────────────────────────────────────────────────────────


def get_schedule() -> dict:
    sched = dict(_default_state()["schedule"])
    stored = _store().load().get("schedule") or {}
    if isinstance(stored, dict):
        for key in ("enabled", "cron", "keep_count", "keep_days"):
            if key in stored:
                sched[key] = stored[key]
    return sched


def set_schedule(enabled: bool, cron: str, keep_count: int, keep_days: int, actor: str = "") -> dict:
    cron = str(cron or "").strip()
    if not cron_utils.is_valid(cron):
        raise SnapshotError(f"Invalid cron expression: {cron!r}", 400)
    keep_count = max(0, min(int(keep_count), 365))
    keep_days = max(0, min(int(keep_days), 3650))
    schedule = {"enabled": bool(enabled), "cron": cron, "keep_count": keep_count, "keep_days": keep_days}

    def _mutate(data: dict) -> dict:
        data["schedule"] = dict(schedule)
        return data["schedule"]

    result = _store().update(_mutate)
    audit_service.record("share_snapshot.schedule", user=actor, target=cron, detail=f"enabled={schedule['enabled']}")
    logger.info("Share snapshot schedule updated by %s: %s", actor or "unknown", schedule)
    return result


# ── filesystem helpers ─────────────────────────────────────────────────────


def _unescape_mounts_field(value: str) -> str:
    out = bytearray()
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 4 <= len(value):
            try:
                out.append(int(value[i + 1 : i + 4], 8))
                i += 4
                continue
            except ValueError:
                # Harmless: the backslash is not a valid \0xx octal escape, so
                # fall through and emit it literally (the loop continues below).
                pass
        out.extend(ch.encode("utf-8", "replace"))
        i += 1
    return out.decode("utf-8", "replace")


def mount_fstype(path: str) -> str:
    """Filesystem type of the mount point containing *path* (longest prefix)."""
    try:
        resolved = os.path.realpath(path)
    except OSError:
        return ""
    best_mount, best_type = "", ""
    try:
        with open(MOUNTS_PATH, encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point = _unescape_mounts_field(parts[1])
                if resolved == mount_point or resolved.startswith(mount_point.rstrip(os.sep) + os.sep):
                    if len(mount_point) > len(best_mount):
                        best_mount, best_type = mount_point, parts[2]
    except OSError:
        logger.warning("Cannot read %s — assuming non-btrfs", MOUNTS_PATH, exc_info=True)
    return best_type


def _share_path(key: str) -> str:
    """Absolute path of shared folder *key*, validated to be an existing dir."""
    path = storage_quota.share_dir(str(key or ""))
    if not path or not os.path.isdir(path):
        raise SnapshotError(f"Unknown or missing shared folder: {key!r}", 404)
    return path


def _snap_root(share_path: str) -> str:
    return os.path.join(share_path, SNAP_DIR_NAME)


def _inside_snap_root(share_path: str, candidate: str) -> bool:
    root = os.path.realpath(_snap_root(share_path))
    real = os.path.realpath(candidate)
    return real == root or real.startswith(root + os.sep)


# ── backends ───────────────────────────────────────────────────────────────


def _hardlink_tree(src: str, dest: str) -> tuple[int, int, int]:
    """Link every regular file/symlink under *src* into *dest*.

    Returns ``(file_count, size_bytes, skipped)``. Directories are recreated;
    ``.ethos-snapshots`` is pruned so snapshots never contain snapshots.
    """
    file_count = 0
    size = 0
    skipped = 0
    seen_inodes: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d != SNAP_DIR_NAME]
        rel = os.path.relpath(dirpath, src)
        target_dir = dest if rel == "." else os.path.join(dest, rel)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError:
            logger.error("Cannot create snapshot directory %s", target_dir, exc_info=True)
            skipped += 1
            continue
        for name in filenames:
            src_file = os.path.join(dirpath, name)
            dest_file = os.path.join(target_dir, name)
            try:
                st = os.lstat(src_file)
            except OSError:
                logger.warning("Snapshot: cannot stat %s — skipping", src_file, exc_info=True)
                skipped += 1
                continue
            try:
                if stat.S_ISLNK(st.st_mode):
                    os.symlink(os.readlink(src_file), dest_file)
                elif stat.S_ISREG(st.st_mode):
                    os.link(src_file, dest_file)
                else:
                    logger.warning("Snapshot: skipping non-regular file %s", src_file)
                    skipped += 1
                    continue
            except OSError:
                logger.warning("Snapshot: cannot link %s — skipping", src_file, exc_info=True)
                skipped += 1
                continue
            if stat.S_ISREG(st.st_mode):
                inode = (st.st_dev, st.st_ino)
                if inode not in seen_inodes:
                    seen_inodes.add(inode)
                    size += st.st_size
                file_count += 1
                if file_count > MAX_FILES_PER_SNAPSHOT:
                    raise SnapshotError(
                        f"Share tree exceeds {MAX_FILES_PER_SNAPSHOT} files — refusing to snapshot", 409
                    )
    return file_count, size, skipped


def _btrfs_snapshot(share_path: str, dest: str) -> bool:
    """Try a read-only btrfs subvolume snapshot. True on success."""
    try:
        proc = _run(["btrfs", "subvolume", "snapshot", "-r", share_path, dest])
    except (OSError, subprocess.TimeoutExpired):
        logger.info("btrfs snapshot of %s unavailable — falling back to hardlinks", share_path, exc_info=True)
        return False
    if proc.returncode != 0:
        # Not a subvolume root (or btrfs-progs missing) — the hardlink fallback covers it.
        logger.info(
            "btrfs snapshot of %s refused (%s) — falling back to hardlinks", share_path, proc.stderr.strip()[:200]
        )
        return False
    return True


def _delete_snapshot_files(share_path: str, entry: dict) -> None:
    """Remove the on-disk tree of one snapshot (best effort, never raises)."""
    snap_path = str(entry.get("snapshot_path") or "")
    if not snap_path or not _inside_snap_root(share_path, snap_path):
        logger.error("Refusing to delete snapshot outside %s: %r", share_path, snap_path)
        return
    try:
        if entry.get("backend") == "btrfs" and os.path.isdir(snap_path):
            _run(["btrfs", "property", "set", snap_path, "ro", "false"], timeout=30)
            proc = _run(["btrfs", "subvolume", "delete", snap_path])
            if proc.returncode != 0:
                logger.error("btrfs subvolume delete failed for %s: %s", snap_path, proc.stderr.strip()[:200])
                return
        elif os.path.isdir(snap_path):
            shutil.rmtree(snap_path)
    except (OSError, subprocess.TimeoutExpired):
        logger.error("Cannot remove snapshot tree %s", snap_path, exc_info=True)


# ── public API ─────────────────────────────────────────────────────────────


def list_snapshots() -> list[dict]:
    """All share snapshots, newest first, with a live ``exists`` flag."""
    snapshots = _store().load().get("snapshots") or []
    out = []
    for entry in snapshots:
        item = dict(entry)
        share_path = str(entry.get("path") or "")
        item["exists"] = bool(share_path) and os.path.isdir(str(entry.get("snapshot_path") or ""))
        item["share_exists"] = bool(share_path) and os.path.isdir(share_path)
        out.append(item)
    out.sort(key=lambda s: s.get("epoch") or 0, reverse=True)
    return out


def create_snapshot(key: str, actor: str = "", note: str = "") -> dict:
    """Create one point-in-time snapshot of shared folder *key*."""
    share_path = _share_path(key)
    snap_id = uuid.uuid4().hex[:12]
    snap_root = _snap_root(share_path)
    dest = os.path.join(snap_root, snap_id)
    try:
        os.makedirs(snap_root, exist_ok=True)
    except PermissionError as exc:
        # File ops run as the ethos-nas service user — a share it cannot write
        # must surface a clean 403 with an actionable detail, never a bare 500.
        raise SnapshotError(
            f"The EthOS service user cannot write to {share_path} — snapshots need a "
            f"writable share (check ownership/ACLs): {exc}",
            403,
        ) from exc
    except OSError as exc:
        raise SnapshotError(f"Cannot write snapshot directory under {share_path}: {exc}", 500) from exc

    backend = "hardlink"
    file_count = size = skipped = 0
    if mount_fstype(share_path) == "btrfs" and _btrfs_snapshot(share_path, dest):
        backend = "btrfs"
        # Measure the fresh snapshot like any other tree (read-only is fine for reading).
        for dirpath, dirnames, filenames in os.walk(dest):
            dirnames[:] = [d for d in dirnames if d != SNAP_DIR_NAME]
            for name in filenames:
                try:
                    st = os.lstat(os.path.join(dirpath, name))
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    file_count += 1
                    size += st.st_size
    else:
        file_count, size, skipped = _hardlink_tree(share_path, dest)

    now = datetime.now(timezone.utc)
    entry = {
        "id": snap_id,
        "key": key,
        "path": share_path,
        "snapshot_path": dest,
        "backend": backend,
        "created_at": now.isoformat(timespec="seconds"),
        "epoch": int(now.timestamp()),
        "size_bytes": size,
        "file_count": file_count,
        "skipped": skipped,
        "note": str(note or "")[:200],
        "actor": actor,
    }

    def _mutate(data: dict) -> dict:
        data.setdefault("snapshots", []).append(dict(entry))
        return entry

    _store().update(_mutate)
    audit_service.record(
        "share_snapshot.create", user=actor, target=f"{key}@{snap_id}", detail=f"backend={backend} files={file_count}"
    )
    emit_event(
        "share_snapshot",
        f"Snapshot created: {key}",
        f"{file_count} file(s), {_fmt_bytes(size)} ({backend})",
        source="share-snapshots",
        dedupe_key=f"share-snapshot-create-{snap_id}",
    )
    logger.info("Created %s snapshot of %s (%d files, %d bytes)", backend, key, file_count, size)
    return entry


def delete_snapshot(snapshot_id: str, actor: str = "") -> dict:
    """Delete one snapshot (tree + store entry)."""
    snapshots = _store().load().get("snapshots") or []
    entry = next((s for s in snapshots if s.get("id") == snapshot_id), None)
    if entry is None:
        raise SnapshotError(f"Unknown snapshot: {snapshot_id!r}", 404)
    share_path = str(entry.get("path") or "")
    _delete_snapshot_files(share_path, entry)

    def _mutate(data: dict) -> dict:
        data["snapshots"] = [s for s in data.get("snapshots", []) if s.get("id") != snapshot_id]
        return {"ok": True}

    _store().update(_mutate)
    audit_service.record("share_snapshot.delete", user=actor, target=f"{entry.get('key')}@{snapshot_id}")
    logger.info("Deleted snapshot %s of %s", snapshot_id, entry.get("key"))
    return {"ok": True}


def restore_snapshot(snapshot_id: str, actor: str = "") -> dict:
    """Copy every file of one snapshot back into its live share folder.

    Existing files are overwritten from the snapshot; entries that exist only
    in the live tree are left alone (restore never deletes). Confirmation is
    enforced by the router before this runs.
    """
    snapshots = _store().load().get("snapshots") or []
    entry = next((s for s in snapshots if s.get("id") == snapshot_id), None)
    if entry is None:
        raise SnapshotError(f"Unknown snapshot: {snapshot_id!r}", 404)
    share_path = str(entry.get("path") or "")
    snap_path = str(entry.get("snapshot_path") or "")
    if not os.path.isdir(share_path):
        raise SnapshotError(f"Share folder is missing: {share_path!r}", 409)
    if not os.path.isdir(snap_path) or not _inside_snap_root(share_path, snap_path):
        raise SnapshotError("Snapshot tree is missing (unmounted volume?) — cannot restore", 409)

    restored = 0
    for dirpath, dirnames, filenames in os.walk(snap_path):
        dirnames[:] = [d for d in dirnames if d != SNAP_DIR_NAME]
        rel = os.path.relpath(dirpath, snap_path)
        target_dir = share_path if rel == "." else os.path.join(share_path, rel)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError:
            logger.error("Restore: cannot create %s", target_dir, exc_info=True)
            continue
        for name in filenames:
            src_file = os.path.join(dirpath, name)
            dest_file = os.path.join(target_dir, name)
            try:
                st = os.lstat(src_file)
                if stat.S_ISLNK(st.st_mode):
                    if os.path.lexists(dest_file):
                        os.remove(dest_file)
                    os.symlink(os.readlink(src_file), dest_file)
                elif stat.S_ISREG(st.st_mode):
                    if os.path.exists(dest_file) and os.path.samefile(src_file, dest_file):
                        # Hardlink snapshot of an untouched file — already identical.
                        continue
                    shutil.copy2(src_file, dest_file)
                else:
                    continue
            except (OSError, shutil.Error):
                logger.error("Restore: cannot copy %s → %s", src_file, dest_file, exc_info=True)
                continue
            restored += 1

    audit_service.record(
        "share_snapshot.restore", user=actor, target=f"{entry.get('key')}@{snapshot_id}", detail=f"files={restored}"
    )
    emit_event(
        "share_snapshot",
        f"Snapshot restored: {entry.get('key')}",
        f"{restored} file(s) copied back from {snapshot_id}",
        source="share-snapshots",
        dedupe_key=f"share-snapshot-restore-{snapshot_id}",
    )
    logger.info("Restored %d file(s) from snapshot %s into %s", restored, snapshot_id, share_path)
    return {"ok": True, "restored": restored, "key": entry.get("key")}


def apply_retention() -> list[dict]:
    """Drop snapshots beyond ``keep_count`` (per share) or ``keep_days``."""
    schedule = get_schedule()
    keep_count = int(schedule.get("keep_count") or 0)
    keep_days = int(schedule.get("keep_days") or 0)
    if keep_count <= 0 and keep_days <= 0:
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).timestamp() if keep_days > 0 else None

    doomed: set[str] = set()

    def _mutate(data: dict) -> list[dict]:
        snapshots = data.get("snapshots") or []
        by_key: dict[str, list[dict]] = {}
        for snap in snapshots:
            by_key.setdefault(str(snap.get("key")), []).append(snap)
        for group in by_key.values():
            group.sort(key=lambda s: s.get("epoch") or 0, reverse=True)
            if keep_count > 0:
                doomed.update(str(s.get("id")) for s in group[keep_count:])
            if cutoff is not None:
                doomed.update(str(s.get("id")) for s in group if (s.get("epoch") or 0) < cutoff)
        removed = [s for s in snapshots if str(s.get("id")) in doomed]
        data["snapshots"] = [s for s in snapshots if str(s.get("id")) not in doomed]
        return removed

    removed = _store().update(_mutate)
    for entry in removed:
        _delete_snapshot_files(str(entry.get("path") or ""), entry)
    if removed:
        audit_service.record("share_snapshot.retention", detail=f"removed={len(removed)}")
        emit_event(
            "share_snapshot",
            "Snapshot retention applied",
            f"{len(removed)} snapshot(s) removed by the retention policy",
            source="share-snapshots",
            dedupe_key=f"share-snapshot-retention-{datetime.now(timezone.utc).strftime('%Y%m%d%H')}",
        )
        logger.info("Retention removed %d snapshot(s)", len(removed))
    return removed


def run_scheduled(actor: str = "scheduler") -> dict:
    """Snapshot every shared folder, then apply retention (schedule tick)."""
    created = 0
    failed = 0
    try:
        shares = storage_quota.list_shares()
    except Exception:
        logger.error("Scheduled share snapshots: cannot list shared folders", exc_info=True)
        shares = []
    for share in shares:
        key = str(share.get("key") or "")
        if not key:
            continue
        try:
            create_snapshot(key, actor=actor, note="scheduled")
            created += 1
        except SnapshotError as exc:
            failed += 1
            logger.warning("Scheduled snapshot of %s skipped: %s", key, exc.message)
        except Exception:
            failed += 1
            logger.error("Scheduled snapshot of %s failed", key, exc_info=True)
    removed = apply_retention()
    if created or failed:
        emit_event(
            "share_snapshot",
            "Scheduled share snapshots done",
            f"{created} created, {failed} failed, {len(removed)} removed by retention",
            source="share-snapshots",
            dedupe_key=f"share-snapshot-scheduled-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}",
        )
    return {"created": created, "failed": failed, "removed": len(removed)}


def _fmt_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


# ── scheduler loop (in-process, modelled on backup_scheduler) ─────────────


async def _tick() -> None:
    global _last_fired_minute
    schedule = get_schedule()
    if not schedule.get("enabled"):
        return
    cron = str(schedule.get("cron") or "").strip()
    if not cron_utils.is_valid(cron):
        logger.warning("Share snapshot schedule has an invalid cron expression %r", cron)
        return
    now = datetime.now()
    minute_key = now.strftime("%Y-%m-%d %H:%M")
    if _last_fired_minute == minute_key:
        return
    if cron_utils.matches(cron, now):
        _last_fired_minute = minute_key
        logger.info("Share snapshot scheduler firing (%s)", cron)
        await asyncio.to_thread(run_scheduled)


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Share snapshot scheduler tick failed", exc_info=True)
        await asyncio.sleep(30)


def start_scheduler() -> None:
    global _scheduler_task
    if _scheduler_task is not None and not _scheduler_task.done():
        return
    _scheduler_task = asyncio.create_task(_loop(), name="share-snapshots-scheduler")
    logger.info("Share snapshot scheduler started")


async def stop_scheduler() -> None:
    global _scheduler_task
    task = _scheduler_task
    _scheduler_task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        # Shutdown path: a cancelled/ticking scheduler must never block stop.
        pass
