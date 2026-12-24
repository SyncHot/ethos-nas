"""EthOS NAS — File Versions (read history from Backup Manager snapshots).

DSM-style "previous versions" for File Station, built on the snapshot
generations Backup Manager v2 already writes (services/backup_layout.py):

    <destination>/<basename(source)>/snapshots/<generation>/data/<relative path>

``list_versions(abs_path)`` walks every *folder* backup schedule whose source
is an ancestor of ``abs_path`` and reports one entry per generation that still
contains the file. ``restore_version`` copies a chosen generation back next to
the current file (never overwriting it — the restored copy gets a
``.<generation>`` suffix when the original path is taken).

Security: callers must pass an already-sanitized absolute path (the router
runs ``path_scope.sanitize`` first), so a user can only enumerate/restore
versions of files inside their own scope. Snapshot payloads are read-only here;
nothing in this module writes to the backup destination.
"""

import logging
import os
import re
import shutil
from datetime import datetime, timezone

from backend.services import backup_layout, backup_store

logger = logging.getLogger("ethos-nas.services.file_versions")

# Generation directory names are ISO-ish timestamps ("2026-12-24T22-00-00");
# anything else (e.g. the migrated "legacy" generation) is kept as-is after
# stripping path separators.
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_generation(generation: str) -> str:
    cleaned = _UNSAFE_NAME.sub("-", (generation or "").strip())
    return cleaned.strip("-.") or "version"


def _snapshot_candidates(abs_path: str) -> list[tuple[dict, str, str]]:
    """(schedule, generation, snapshot file path) for every stored version."""
    abs_path = os.path.realpath(abs_path)
    found: list[tuple[dict, str, str]] = []
    try:
        schedules = backup_store.load_schedules()
    except Exception:
        logger.error("File versions: could not load backup schedules", exc_info=True)
        return found
    for schedule in schedules:
        if backup_store.norm_type(schedule.get("type")) != "folder":
            continue  # docker-compose / packages snapshots never hold user files
        source = (schedule.get("source") or "").rstrip("/")
        if not source or abs_path == source or not abs_path.startswith(source + os.sep):
            continue  # the schedule does not back up this file's tree
        rel = os.path.relpath(abs_path, source)
        root = backup_layout.snapshots_root(schedule)
        try:
            generations = sorted(os.listdir(root), reverse=True)
        except OSError:
            continue  # no snapshots yet (or destination offline) — not an error
        for generation in generations:
            candidate = os.path.join(root, generation, "data", rel)
            # lexists: a version of a dangling symlink is still a version.
            if os.path.lexists(candidate):
                found.append((schedule, generation, candidate))
    return found


def list_versions(abs_path: str) -> list[dict]:
    """Versions of ``abs_path`` stored in backup snapshots, newest first."""
    versions: list[dict] = []
    for schedule, generation, candidate in _snapshot_candidates(abs_path):
        try:
            st = os.stat(candidate)
        except OSError:
            continue  # generation removed between listing and stat — skip
        versions.append(
            {
                "schedule_id": schedule.get("id"),
                "schedule_name": schedule.get("name") or os.path.basename(schedule.get("source") or ""),
                "generation": generation,
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    versions.sort(key=lambda v: v["generation"], reverse=True)
    return versions


def restore_version(abs_path: str, schedule_id: str, generation: str) -> str:
    """Copy one snapshot version back next to ``abs_path``; returns the path.

    The current file is never overwritten: when the original path is taken the
    restored copy becomes ``<stem>.<generation><ext>`` in the same folder.
    """
    abs_path = os.path.realpath(abs_path)
    match = next(
        (
            (sched, gen, cand)
            for sched, gen, cand in _snapshot_candidates(abs_path)
            if sched.get("id") == schedule_id and gen == generation
        ),
        None,
    )
    if match is None:
        raise FileNotFoundError(f"No snapshot version {generation!r} for this file")
    _schedule, _gen, candidate = match

    parent = os.path.dirname(abs_path)
    dest = abs_path
    if os.path.exists(dest):
        stem, ext = os.path.splitext(abs_path)
        dest = f"{stem}.{_safe_generation(generation)}{ext}"
        counter = 1
        while os.path.exists(dest):
            dest = f"{stem}.{_safe_generation(generation)}.{counter}{ext}"
            counter += 1
    try:
        shutil.copy2(candidate, dest)
    except OSError:
        logger.error("File version restore failed %s → %s", candidate, dest, exc_info=True)
        raise
    return dest
