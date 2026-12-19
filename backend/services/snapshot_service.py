"""EthOS NAS — btrfs/zfs snapshot service (#144).

Browse and restore filesystem snapshots from the Storage app:

- Volumes are the mounted btrfs/zfs filesystems (parsed from /proc/mounts,
  ``MOUNTS_PATH`` is overridable for tests). Nothing else is offered.
- Listing: btrfs uses ``btrfs subvolume list -t`` (creation time approximated
  from the subvolume directory mtime — the list output carries no timestamp);
  zfs uses ``zfs list -t snapshot`` (real creation epoch, recursive).
- File-level restore: snapshots are browsed read-only through their on-disk
  path (btrfs: ``<mount>/<subvol>``, zfs: ``<mount>/.zfs/snapshot/<name>``)
  and selected entries are copied back into a live directory. The copy runs in
  a worker thread with byte-level progress, polled like the Files app ops.
- Rollback: zfs → ``zfs rollback -r <dataset>@<snapshot>``; btrfs → safety
  snapshot of the current state first, then subvolume delete + rename. A busy
  (mounted) subvolume cannot be replaced in place — the call refuses with 409
  and keeps the safety snapshot. Every rollback requires an explicit confirm
  flag and is audited (audit_service + notification event + child logger).

Hard rules honoured: argument lists only (never shell=True), every failure
path logs, no secrets in logs.
"""

import asyncio
import contextvars
import logging
import os
import shutil
import subprocess
import time
import uuid

from backend.services import audit_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.snapshot_service")

SUPPORTED_FSTYPES = ("btrfs", "zfs")
MOUNTS_PATH = "/proc/mounts"  # overridable for tests
MAX_LIST_ENTRIES = 500
_COPY_CHUNK = 4 * 1024 * 1024

# Path fragments that mark a btrfs subvolume as a snapshot (snapper, timeshift,
# manual conventions). Everything else is reported as a plain "subvolume".
_SNAPSHOT_HINTS = ("snapshot", ".snapshots", "@snap")


class SnapshotError(Exception):
    """User-facing error carrying an HTTP status for the router."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _run(cmd: list[str], timeout: int = 20):
    """Run a command (argument list only). Returns the CompletedProcess.

    Module-level so tests can fake the btrfs/zfs CLIs without root.
    """
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _unescape_mounts_field(value: str) -> str:
    """/proc/mounts escapes spaces/backslashes/tabs/newlines as \\0xx octal."""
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


def list_volumes() -> list[dict]:
    """Mounted btrfs/zfs filesystems, deduplicated per mountpoint."""
    volumes: list[dict] = []
    seen: set[str] = set()
    try:
        with open(MOUNTS_PATH, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        logger.error("Cannot read %s — snapshot volumes unavailable", MOUNTS_PATH, exc_info=True)
        return []
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        device, mountpoint, fstype = _unescape_mounts_field(parts[0]), _unescape_mounts_field(parts[1]), parts[2]
        if fstype not in SUPPORTED_FSTYPES or mountpoint in seen:
            continue
        seen.add(mountpoint)
        volumes.append({"mountpoint": mountpoint, "source": device, "fstype": fstype})
    volumes.sort(key=lambda v: v["mountpoint"])
    return volumes


def _find_volume(mountpoint: str) -> dict | None:
    for vol in list_volumes():
        if vol["mountpoint"] == mountpoint:
            return vol
    return None


def _require_supported_volume(mountpoint: str) -> dict:
    """AC #3: refuse anything that is not a mounted btrfs/zfs volume."""
    vol = _find_volume(mountpoint)
    if vol is None or vol["fstype"] not in SUPPORTED_FSTYPES:
        raise SnapshotError(f"{mountpoint or '(none)'} is not a mounted btrfs/zfs volume", 400)
    return vol


def _is_snapshot_path(rel_path: str) -> bool:
    lowered = rel_path.lower()
    return any(hint in lowered for hint in _SNAPSHOT_HINTS)


def _btrfs_subvolumes(mountpoint: str) -> list[dict]:
    """Parse `btrfs subvolume list -t`; creation time ≈ subvolume dir mtime."""
    try:
        proc = _run(["btrfs", "subvolume", "list", "-t", mountpoint])
    except (OSError, subprocess.TimeoutExpired):
        logger.error("btrfs subvolume list failed for %s", mountpoint, exc_info=True)
        return []
    if proc.returncode != 0:
        logger.error("btrfs subvolume list rc=%s for %s: %s", proc.returncode, mountpoint, proc.stderr.strip())
        return []
    subs: list[dict] = []
    for line in proc.stdout.splitlines():
        if " path " not in line:
            continue
        rel_path = line.split(" path ", 1)[1].strip()
        if not rel_path:
            continue
        full = os.path.join(mountpoint, rel_path)
        try:
            created = int(os.stat(full).st_mtime)
        except OSError:
            created = 0
        subs.append(
            {
                "name": rel_path,
                "path": full,
                "created": created,
                "size_bytes": None,
                "type": "snapshot" if _is_snapshot_path(rel_path) else "subvolume",
            }
        )
    return subs


def _zfs_dataset(mountpoint: str) -> str | None:
    """Resolve the zfs dataset mounted at *mountpoint* (deepest match wins)."""
    try:
        proc = _run(["zfs", "list", "-H", "-p", "-o", "name,mountpoint"])
    except (OSError, subprocess.TimeoutExpired):
        logger.error("zfs list failed", exc_info=True)
        return None
    if proc.returncode != 0:
        logger.error("zfs list rc=%s: %s", proc.returncode, proc.stderr.strip())
        return None
    best: str | None = None
    for line in proc.stdout.splitlines():
        name, _, mp = line.partition("\t")
        if mp == mountpoint and (best is None or len(name) > len(best)):
            best = name
    return best


def _zfs_snapshots(mountpoint: str) -> list[dict]:
    dataset = _zfs_dataset(mountpoint)
    if not dataset:
        return []
    try:
        proc = _run(["zfs", "list", "-H", "-p", "-r", "-t", "snapshot", "-o", "name,creation,used,refer", dataset])
    except (OSError, subprocess.TimeoutExpired):
        logger.error("zfs list -t snapshot failed for %s", dataset, exc_info=True)
        return []
    if proc.returncode != 0:
        logger.error("zfs list -t snapshot rc=%s: %s", proc.returncode, proc.stderr.strip())
        return []
    snaps: list[dict] = []
    for line in proc.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) < 2 or "@" not in cols[0]:
            continue
        full_name, short = cols[0].rsplit("@", 1)
        if not full_name.startswith(dataset):
            continue
        try:
            created = int(float(cols[1]))
        except ValueError:
            created = 0
        try:
            size = int(cols[2]) if len(cols) > 2 else None
        except ValueError:
            size = None
        snaps.append(
            {
                "name": short,
                "dataset": full_name,
                "path": os.path.join(mountpoint, ".zfs", "snapshot", short),
                "created": created,
                "size_bytes": size,
                "type": "snapshot",
            }
        )
    return snaps


def list_snapshots(mountpoint: str) -> list[dict]:
    """Snapshots (and subvolumes) of one mounted btrfs/zfs volume."""
    vol = _require_supported_volume(mountpoint)
    if vol["fstype"] == "zfs":
        return _zfs_snapshots(mountpoint)
    return _btrfs_subvolumes(mountpoint)


def snapshot_root(mountpoint: str, name: str) -> str:
    """On-disk path of a listed snapshot; refuses unknown names/unsupported volumes."""
    vol = _require_supported_volume(mountpoint)
    for snap in list_snapshots(mountpoint):
        if snap["name"] == name:
            return snap["path"]
    raise SnapshotError(f"Snapshot '{name}' not found on {mountpoint}", 404)


def browse_snapshot(mountpoint: str, name: str, rel_path: str = "") -> dict:
    """Read-only listing of one directory inside a snapshot (file-level preview)."""
    root = snapshot_root(mountpoint, name)
    base = os.path.realpath(root)
    target = os.path.realpath(os.path.join(base, rel_path or ""))
    if target != base and not target.startswith(base + os.sep):
        raise SnapshotError("Path escapes the snapshot", 403)
    if not os.path.isdir(target):
        raise SnapshotError(f"Not a directory: {rel_path or '/'}", 404)
    entries: list[dict] = []
    truncated = False
    try:
        with os.scandir(target) as it:
            for entry in it:
                if len(entries) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                    entries.append(
                        {
                            "name": entry.name,
                            "is_dir": entry.is_dir(follow_symlinks=False),
                            "size_bytes": st.st_size if entry.is_file(follow_symlinks=False) else None,
                            "modified": int(st.st_mtime),
                        }
                    )
                except OSError:
                    continue
    except OSError:
        logger.error("Cannot list snapshot directory %s", target, exc_info=True)
        raise SnapshotError("Snapshot directory is not readable", 404) from None
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return {"path": rel_path or "/", "entries": entries, "truncated": truncated}


# ── File-level restore (background op with byte progress) ────────────────────

_OPS: dict[str, dict] = {}
_OPS_MAX = 32


def _prune_ops() -> None:
    for op in sorted(_OPS.values(), key=lambda o: o["started"]):
        if len(_OPS) <= _OPS_MAX:
            return
        if op["status"] != "running":
            del _OPS[op["op_id"]]


def _op_percent(op: dict) -> float:
    if op.get("bytes_total"):
        return round(min(100.0, 100.0 * op["bytes_done"] / op["bytes_total"]), 1)
    if op.get("total"):
        return round(100.0 * op["index"] / op["total"], 1)
    return 0.0


def get_restore_op(op_id: str) -> dict | None:
    op = _OPS.get(op_id)
    if not op:
        return None
    snap = {k: v for k, v in op.items() if k != "_task"}
    snap["percent"] = _op_percent(op)
    return snap


def _copy_with_progress(src: str, dst: str, op: dict) -> None:
    """Chunked file copy that keeps op['bytes_done'] live.

    I/O errors propagate to the per-item handler in _restore_worker (which
    logs and records the failure); the local try/except only adds context.
    """
    done_before = op["bytes_done"]
    try:
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            while True:
                chunk = fin.read(_COPY_CHUNK)
                if not chunk:
                    break
                fout.write(chunk)
                op["bytes_done"] = done_before + fout.tell()
    except OSError as exc:
        logger.error("Snapshot restore copy failed %s → %s", src, dst, exc_info=True)
        raise OSError(f"copy {src} → {dst}: {exc}") from exc


def _restore_worker(op: dict) -> None:
    root, dest_dir = op["_root"], op["_dest"]
    try:
        for rel in op["sources_rel"]:
            src = os.path.join(root, rel)
            dst = os.path.join(dest_dir, rel)
            op["current"] = rel
            try:
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True, copy_function=_copy_tracked)
                else:
                    os.makedirs(os.path.dirname(dst) or dest_dir, exist_ok=True)
                    _copy_with_progress(src, dst, op)
                op["succeeded"] += 1
            except Exception as exc:  # per-item failure must not kill the op
                logger.error("Snapshot restore failed for %s", rel, exc_info=True)
                op["failed"] += 1
                op["details"].append({"path": rel, "status": "error", "reason": str(exc)})
            op["index"] += 1
    finally:
        op["status"] = "done"
        op["_task"] = None


_CURRENT_OP: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_current_op", default=None)


def _copy_tracked(src: str, dst: str, **_kwargs) -> None:
    """copytree copy_function that tracks bytes into the running op."""
    op = _CURRENT_OP.get()
    if op is None:
        shutil.copy2(src, dst)
        return
    try:
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    except OSError as exc:
        logger.error("Snapshot restore mkdir failed for %s", dst, exc_info=True)
        raise OSError(f"mkdir {dst}: {exc}") from exc
    _copy_with_progress(src, dst, op)


async def start_restore(mountpoint: str, name: str, rel_paths: list[str], dest_dir: str) -> str:
    """Start a background restore of snapshot entries into *dest_dir*.

    *dest_dir* is already scope-checked by the router (path_scope.sanitize).
    Returns the op_id for GET /api/storage/snapshots/ops/{op_id}.
    """
    if not rel_paths:
        raise SnapshotError("No paths selected", 400)
    root = snapshot_root(mountpoint, name)
    base = os.path.realpath(root)
    abs_sources: list[str] = []
    for rel in rel_paths:
        real = os.path.realpath(os.path.join(base, rel))
        if real != base and not real.startswith(base + os.sep):
            raise SnapshotError(f"Path escapes the snapshot: {rel}", 403)
        if not os.path.exists(real):
            raise SnapshotError(f"Not found in snapshot: {rel}", 404)
        abs_sources.append(real)
    if not os.path.isdir(dest_dir):
        raise SnapshotError(f"Destination is not a directory: {dest_dir}", 400)

    def _total(p: str) -> int:
        total = 0
        if os.path.isfile(p):
            total = os.path.getsize(p)
        else:
            for dirpath, _dirs, files in os.walk(p):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, f))
                    except OSError:
                        continue
        return total

    bytes_total = await asyncio.to_thread(lambda: sum(_total(p) for p in abs_sources))
    op_id = uuid.uuid4().hex[:12]
    op = {
        "op_id": op_id,
        "action": "snapshot_restore",
        "status": "running",
        "snapshot": name,
        "mountpoint": mountpoint,
        "dest_dir": dest_dir,
        "sources_rel": [os.path.relpath(p, base) for p in abs_sources],
        "_root": base,
        "_dest": dest_dir,
        "total": len(abs_sources),
        "index": 0,
        "current": None,
        "bytes_total": bytes_total,
        "bytes_done": 0,
        "succeeded": 0,
        "failed": 0,
        "details": [],
        "started": time.time(),
    }
    _prune_ops()
    _OPS[op_id] = op
    token = _CURRENT_OP.set(op)
    try:
        op["_task"] = asyncio.create_task(asyncio.to_thread(_restore_worker, op))
    finally:
        _CURRENT_OP.reset(token)
    logger.info("Snapshot restore started: %s@%s → %s (%d items)", mountpoint, name, dest_dir, len(abs_sources))
    return op_id


# ── Rollback (confirm + audit) ────────────────────────────────────────────────


def rollback(mountpoint: str, name: str, confirm: bool, actor: str = "") -> dict:
    """Roll a volume back to *name*. Requires confirm=True; audited.

    zfs: ``zfs rollback -r``. btrfs: safety snapshot of the current subvolume
    first, then delete + rename — refuses with 409 when the subvolume is busy
    (mounted), which is the normal case for a live root data subvolume.
    """
    vol = _require_supported_volume(mountpoint)  # AC #3: refuse non-btrfs/zfs
    if not confirm:
        raise SnapshotError("Rollback requires explicit confirmation", 400)
    snap = next((s for s in list_snapshots(mountpoint) if s["name"] == name), None)
    if snap is None:
        raise SnapshotError(f"Snapshot '{name}' not found on {mountpoint}", 404)

    if vol["fstype"] == "zfs":
        dataset = snap.get("dataset") or _zfs_dataset(mountpoint)
        if not dataset:
            raise SnapshotError("Cannot resolve the zfs dataset for this mount", 500)
        proc = _run(["zfs", "rollback", "-r", f"{dataset}@{name}"], timeout=120)
        if proc.returncode != 0:
            logger.error("zfs rollback failed rc=%s: %s", proc.returncode, proc.stderr.strip())
            raise SnapshotError(proc.stderr.strip() or "zfs rollback failed", 500)
    else:
        owner = _btrfs_owner_subvolume(mountpoint, snap["name"])
        if not owner:
            raise SnapshotError("Cannot resolve the owning subvolume for this btrfs snapshot", 400)
        owner_path = os.path.join(mountpoint, owner)
        safety_rel = f"{owner}.ethos-safety-{int(time.time())}"
        safety_path = os.path.join(mountpoint, safety_rel)
        proc = _run(["btrfs", "subvolume", "snapshot", owner_path, safety_path], timeout=120)
        if proc.returncode != 0:
            logger.error("btrfs safety snapshot failed rc=%s: %s", proc.returncode, proc.stderr.strip())
            raise SnapshotError(proc.stderr.strip() or "Could not create the safety snapshot", 500)
        proc = _run(["btrfs", "subvolume", "delete", owner_path], timeout=120)
        if proc.returncode != 0:
            logger.error(
                "btrfs rollback refused (busy?): rc=%s stderr=%s — safety snapshot kept at %s",
                proc.returncode,
                proc.stderr.strip(),
                safety_path,
            )
            raise SnapshotError(
                f"Volume is in use and cannot be replaced in place (safety snapshot kept: {safety_rel}). "
                "Unmount it first, then retry.",
                409,
            )
        proc = _run(["btrfs", "subvolume", "rename", snap["path"], owner_path], timeout=120)
        if proc.returncode != 0:
            logger.error("btrfs subvolume rename failed rc=%s: %s", proc.returncode, proc.stderr.strip())
            raise SnapshotError(proc.stderr.strip() or "btrfs rollback rename failed", 500)

    audit_service.record("snapshot.rollback", user=actor, target=f"{mountpoint}@{name}", detail=vol["fstype"])
    emit_event(
        "snapshot",
        "Snapshot rollback",
        f"{actor or 'system'} rolled {mountpoint} back to '{name}' ({vol['fstype']}).",
        source="storage",
    )
    logger.info("Rollback done: %s@%s (%s) by %s", mountpoint, name, vol["fstype"], actor or "?")
    return {"ok": True, "mountpoint": mountpoint, "snapshot": name, "fstype": vol["fstype"]}


def _btrfs_owner_subvolume(mountpoint: str, snap_name: str) -> str | None:
    """Longest non-snapshot subvolume path that contains the snapshot."""
    subs = [s["name"] for s in _btrfs_subvolumes(mountpoint)]
    candidates = [s for s in subs if not _is_snapshot_path(s) and snap_name.startswith(s + "/")]
    if not candidates:
        return None
    return max(candidates, key=len)
