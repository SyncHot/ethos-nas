"""Retention for caches, trash and abandoned uploads (TODO.md P0-11).

Everything EthOS writes under `settings.DATA_DIR` that can grow without bound:

  temp_chunks/   — abandoned chunked uploads (TTL)
  transcodes/    — temporary playback transcodes (TTL)
  trash/         — per-user recycle bins (age policy applied per trashed item)
  thumbnails/    — image thumbnail cache (LRU file cap)
  video_thumbs/  — video frame cache (LRU file cap)
  *.part orphans — cancelled uploads / killed copies leave ``<dst>.part`` next
                  to the destination; regular files older than
                  PART_FILE_MAX_AGE_HOURS under PART_SWEEP_ROOTS are reaped (#17)
  json_store backups — a damaged store is quarantined to
                  ``<name>.corrupt-<ts>.json`` and every schema migration copies
                  the old payload to ``<name>.v<N>-<ts>.json``; the newest
                  QUARANTINE_KEEP of each kind per store survive (#418)

The same loop keeps the state archives fresh: once a day it asks
`services/config_archive` for a snapshot of every JSON store + the gallery index
(kept in `<DATA_DIR>/snapshots/`, newest `CONFIG_SNAPSHOT_KEEP`).

The sweep runs in a lifespan-managed background loop (default every 6 h) and is
safe to call manually. Besides the directories listed above it only ever removes
stale ``*.part`` orphans from PART_SWEEP_ROOTS, never follows symlinks, and logs
a single INFO line per run plus WARNINGs per failure.
"""

import asyncio
import logging
import os
import re
import shutil
import time
from pathlib import Path

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.retention_service")

_sweeper_task: asyncio.Task | None = None

# ── Retention policy (persisted, UI-editable — #155) ────────────────────────
# The trash age limit used to come from env only (settings.TRASH_RETENTION_DAYS).
# Admins can now override it through Settings → System; the store keeps the
# override in <DATA_DIR>/retention_policy.json and the env value stays the
# default while no override is stored. Resolved at call time (not import time)
# so tests can point settings.DATA_DIR at a temp directory.
POLICY_MIN_DAYS = 1
POLICY_MAX_DAYS = 3650


def _policy_store() -> json_store.Store:
    return json_store.get(settings.DATA_DIR / "retention_policy.json", dict, version=1)


def get_policy() -> dict:
    """Effective retention policy. ``trash_retention_days`` is the stored
    override when present and valid, otherwise the env default; ``source``
    tells the UI which one is active."""
    env_default = int(settings.TRASH_RETENTION_DAYS)
    stored = (_policy_store().load() or {}).get("trash_retention_days")
    if isinstance(stored, int) and not isinstance(stored, bool) and POLICY_MIN_DAYS <= stored <= POLICY_MAX_DAYS:
        return {"trash_retention_days": stored, "source": "stored", "env_default": env_default}
    return {"trash_retention_days": env_default, "source": "env", "env_default": env_default}


def set_trash_retention_days(days: int) -> dict:
    """Persist the trash age limit (days). Raises ``ValueError`` on invalid
    input; returns the effective policy after the update."""
    if not isinstance(days, int) or isinstance(days, bool) or not POLICY_MIN_DAYS <= days <= POLICY_MAX_DAYS:
        raise ValueError(
            f"Trash retention must be a whole number of days between {POLICY_MIN_DAYS} and {POLICY_MAX_DAYS}"
        )

    def _mutate(data: dict) -> dict:
        # json_store.update() writes back the mutated object — mutate in place.
        data["trash_retention_days"] = days
        return data

    _policy_store().update(_mutate)
    logger.info("Retention policy: trash retention set to %d day(s)", days)
    return get_policy()


def _entry_mtime(entry: Path) -> float:
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def _entry_size(entry: Path) -> int:
    if entry.is_symlink():
        return 0
    if entry.is_file():
        try:
            return entry.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in _walk(entry):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _walk(path: Path):
    try:
        yield from os.walk(path)
    except OSError:
        return


def _areas() -> list[tuple[str, Path, float | None, int | None]]:
    """(name, path, max_age_seconds, max_files) — None means "no limit"."""
    return [
        ("temp_chunks", settings.DATA_DIR / "temp_chunks", settings.TEMP_CHUNK_TTL_HOURS * 3600, None),
        ("transcodes", settings.DATA_DIR / "transcodes", settings.TEMP_CHUNK_TTL_HOURS * 3600, None),
        ("trash", settings.DATA_DIR / "trash", get_policy()["trash_retention_days"] * 86400, None),
        ("thumbnails", settings.DATA_DIR / "thumbnails", None, settings.THUMB_CACHE_MAX_FILES),
        ("video_thumbs", settings.DATA_DIR / "video_thumbs", None, settings.VIDEO_THUMB_CACHE_MAX_FILES),
        # Offline downloads prepared by Video Station. `video_render.RenderManager`
        # owns both the files and the job rows (TTL / byte cap / job cap), so here
        # the area is only measured — never swept — to avoid orphaning job rows.
        ("video_exports", settings.DATA_DIR / "video_exports" / "files", None, None),
    ]


def area_names() -> list[str]:
    """Names of the areas retention knows about (for API validation)."""
    return [name for name, *_rest in _areas()]


def _remove(entry: Path) -> tuple[bool, int]:
    """Delete one entry; returns (removed, bytes) and never raises."""
    size = _entry_size(entry)
    try:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    except OSError:
        logger.warning("Retention: could not remove %s", entry, exc_info=True)
        return False, 0
    return True, size


def _part_sweep_roots() -> list[str]:
    """Roots scanned for orphan ``*.part`` files (settings.PART_SWEEP_ROOTS)."""
    raw = getattr(settings, "PART_SWEEP_ROOTS", "") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def _reap_stale_part(entry: Path, cutoff: float) -> tuple[bool, int]:
    """Unlink one stale ``*.part`` file; same (removed, bytes) contract as
    :func:`_remove`. Never raises — a file that vanished under the walk or
    cannot be unlinked is logged and counted as kept."""
    try:
        if entry.is_symlink() or not entry.is_file():
            return False, 0
        if _entry_mtime(entry) >= cutoff:
            return False, 0
        size = _entry_size(entry)
        entry.unlink()
        return True, size
    except OSError:
        logger.warning("Retention: could not reap %s", entry, exc_info=True)
        return False, 0


def _sweep_part_files(now: float | None = None) -> int:
    """Reap ``*.part`` orphans older than ``PART_FILE_MAX_AGE_HOURS`` (#17).

    Cancelled uploads and killed copies can leave ``<dst>.part`` next to the
    destination. Only regular, non-symlink files whose name ends in ``.part``
    are removed from the configured roots; symlinks are never followed and
    nothing else is touched. Returns how many files were reaped; never raises.
    """
    now = time.time() if now is None else now
    cutoff = now - settings.PART_FILE_MAX_AGE_HOURS * 3600
    removed = freed = 0
    for root in _part_sweep_roots():
        try:
            if not os.path.isdir(root):
                continue
            for dirpath, _dirnames, filenames in os.walk(root):
                for fname in filenames:
                    if not fname.endswith(".part"):
                        continue
                    ok, size = _reap_stale_part(Path(dirpath) / fname, cutoff)
                    if ok:
                        removed += 1
                        freed += size
        except OSError:
            logger.warning("Retention: .part sweep of %s failed", root, exc_info=True)
    if removed:
        logger.info("Retention: reaped %d stale .part file(s), freed %.1f MB", removed, freed / 1_048_576)
    return removed


# ── json_store quarantine / migration backups (#418) ────────────────────────
# `json_store` renames a damaged file to `<name>.corrupt-<ts>.json` and copies
# the old payload to `<name>.v<N>-<ts>.json` before every schema migration.
# Nothing else ever removes them, so repeated corruption or upgrades slowly
# leak DATA_DIR. Keep the newest QUARANTINE_KEEP of each kind per store.
QUARANTINE_KEEP = 3
_CORRUPT_BACKUP_RE = re.compile(r"^(?P<stem>.+)\.corrupt-\d+\.json$")
_MIGRATION_BACKUP_RE = re.compile(r"^(?P<stem>.+)\.v\d+-\d+\.json$")


def _backup_scan_dirs() -> list[Path]:
    """Directories that may hold quarantine/migration backups: DATA_DIR itself
    plus every directory a registered store lives in (stores also exist in
    per-user / per-feature subdirectories)."""
    dirs = {settings.DATA_DIR}
    try:
        for path in json_store.registered_paths():
            dirs.add(path.parent)
    except Exception:  # noqa: BLE001 — a registry hiccup must not break the sweep
        logger.warning("Retention: store registry lookup failed", exc_info=True)
    return sorted(dirs)


def _sweep_store_backups() -> int:
    """Prune old ``*.corrupt-*.json`` / ``*.v<N>-*.json`` files (#418).

    Groups the backups by store name and kind, keeps the newest
    :data:`QUARANTINE_KEEP` of each group (mtime, name as tie-break) and
    removes the rest with an INFO log. Only regular, non-symlink files inside
    DATA_DIR / registered-store directories are considered; never raises.
    """
    groups: dict[tuple[str, str, str], list[Path]] = {}
    for directory in _backup_scan_dirs():
        try:
            if not directory.is_dir():
                continue
            entries = [e for e in directory.iterdir() if not e.is_symlink()]
        except OSError:
            logger.warning("Retention: scanning %s failed", directory, exc_info=True)
            continue
        for entry in entries:
            match = _CORRUPT_BACKUP_RE.match(entry.name)
            kind = "corrupt"
            if match is None:
                match = _MIGRATION_BACKUP_RE.match(entry.name)
                kind = "migration"
            if match is None:
                continue
            groups.setdefault((str(directory), match.group("stem"), kind), []).append(entry)

    removed = 0
    for entries in sorted(groups.values()):
        if len(entries) <= QUARANTINE_KEEP:
            continue
        entries.sort(key=lambda p: (_entry_mtime(p), p.name), reverse=True)
        for entry in entries[QUARANTINE_KEEP:]:
            ok, _size = _remove(entry)
            if ok:
                removed += 1
                logger.info("Retention: removed old store backup %s (kept newest %d)", entry.name, QUARANTINE_KEEP)
    if removed:
        logger.info("Retention: pruned %d old quarantine/migration backup file(s)", removed)
    return removed


def sweep(only: list[str] | None = None) -> dict:
    """Apply the retention policy once. Returns a summary (never raises).

    ``only`` limits the run to the named areas (the Disk Cleaner lets an admin
    reclaim one cache at a time); ``None`` sweeps everything, as before.
    """
    now = time.time()
    wanted = {str(name) for name in (only or [])}
    summary: dict = {"removed_files": 0, "freed_bytes": 0, "by_area": {}}

    for name, path, max_age, max_files in _areas():
        if wanted and name not in wanted:
            continue
        removed = freed = 0
        if name == "trash":
            # Per-user namespaces: the age policy applies to each trashed item,
            # never to the top-level user directory (that would erase a whole
            # recycle bin just because the user was idle).
            try:
                from backend.services import trash_service

                result = (
                    trash_service.sweep_retention(max_age)
                    if max_age is not None
                    else {"removed_files": 0, "freed_bytes": 0}
                )
                removed = int(result.get("removed_files", 0))
                freed = int(result.get("freed_bytes", 0))
            except Exception:
                logger.warning("Retention: trash sweep failed", exc_info=True)
            if removed:
                summary["by_area"][name] = {"files": removed, "bytes": freed}
                summary["removed_files"] += removed
                summary["freed_bytes"] += freed
            continue
        try:
            if not path.is_dir():
                continue
            entries = [e for e in path.iterdir() if not e.is_symlink()]

            if max_age is not None:
                cutoff = now - max_age
                for entry in entries:
                    if _entry_mtime(entry) < cutoff:
                        ok, size = _remove(entry)
                        if ok:
                            removed += 1
                            freed += size
                entries = [e for e in entries if e.exists()]

            if max_files is not None and len(entries) > max_files:
                entries.sort(key=_entry_mtime, reverse=True)
                for entry in entries[max_files:]:
                    ok, size = _remove(entry)
                    if ok:
                        removed += 1
                        freed += size
        except OSError:
            logger.warning("Retention: scanning %s failed", path, exc_info=True)

        if removed:
            summary["by_area"][name] = {"files": removed, "bytes": freed}
            summary["removed_files"] += removed
            summary["freed_bytes"] += freed

    # Orphan *.part files next to user-visible destinations (#17). Not a
    # DATA_DIR area: reaped regardless of `only`, reported on its own line.
    try:
        _sweep_part_files(now)
    except Exception:  # noqa: BLE001 — the sweep must never raise
        logger.warning("Retention: .part sweep failed", exc_info=True)

    # Old json_store quarantine / migration backups (#418). DATA_DIR housekeeping
    # like the .part sweep: runs regardless of `only`, logged on its own line.
    try:
        _sweep_store_backups()
    except Exception:  # noqa: BLE001 — the sweep must never raise
        logger.warning("Retention: store-backup sweep failed", exc_info=True)

    if summary["removed_files"]:
        logger.info(
            "Retention: removed %d item(s), freed %.1f MB", summary["removed_files"], summary["freed_bytes"] / 1_048_576
        )
    else:
        logger.debug("Retention: nothing to remove")
    return summary


def usage() -> dict:
    """Per-area file count and byte size, for the Settings/storage view."""
    out: dict = {"areas": {}, "total_bytes": 0, "total_files": 0}
    for name, path, _age, _max in _areas():
        files = size = 0
        if name == "trash":
            try:
                from backend.services import trash_service

                area = trash_service.usage()
            except Exception:
                logger.warning("Retention: trash usage failed", exc_info=True)
                area = {"path": str(path), "files": 0, "bytes": 0}
            out["areas"][name] = area
            out["total_files"] += int(area.get("files", 0))
            out["total_bytes"] += int(area.get("bytes", 0))
            continue
        if path.is_dir():
            for root, _dirs, names in _walk(path):
                for fname in names:
                    files += 1
                    try:
                        size += (Path(root) / fname).stat().st_size
                    except OSError:
                        continue
        out["areas"][name] = {"path": str(path), "files": files, "bytes": size}
        out["total_files"] += files
        out["total_bytes"] += size
    return out


async def _loop() -> None:
    # Let startup finish before touching the disk.
    try:
        await asyncio.sleep(60)
        while True:
            try:
                await asyncio.to_thread(sweep)
            except Exception:
                logger.error("Retention sweep failed", exc_info=True)
            try:
                from backend.services import video_render

                await asyncio.to_thread(video_render.MANAGER.sweep)
            except Exception:
                logger.error("Video export sweep failed", exc_info=True)
            try:
                from backend.services import config_archive

                await asyncio.to_thread(config_archive.maybe_snapshot)
            except Exception:
                logger.error("Daily config snapshot failed", exc_info=True)
            await asyncio.sleep(max(300, settings.RETENTION_INTERVAL))
    except asyncio.CancelledError:
        raise


def start_retention_sweeper() -> None:
    global _sweeper_task
    if _sweeper_task and not _sweeper_task.done():
        return
    _sweeper_task = asyncio.create_task(_loop(), name="retention-sweeper")
    logger.info("Retention sweeper started (every %ds)", settings.RETENTION_INTERVAL)


async def stop_retention_sweeper() -> None:
    global _sweeper_task
    task, _sweeper_task = _sweeper_task, None
    if task and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass  # intentional: a failure here must not break the caller
