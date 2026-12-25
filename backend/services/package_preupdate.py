"""Pre-update restore points for installed packages (ethos-packages#244).

Every package update snapshots the old version's config/compose *before* the
directory swap: a hardlink copy of the package app directory (compose file,
generated overrides, code, private venv) plus the installed record and a small
``meta.json``. Points live under ``<DATA_DIR>/packages/.preupdate/<pkg_id>/``
and are capped at :data:`MAX_POINTS` per package (oldest pruned first), which
gives the Backup Manager UI a QTS-HBS-style "points before update" list with
rollback.

Hardlinks keep the snapshot cheap: an update never modifies the old directory
in place (it is moved away wholesale), so the linked inodes stay valid. The
rollback *restore* uses a plain copy instead, because the restored directory
may later have its override file rewritten in place
(``package_installer._refresh_gpu_override``).

Package *data* (``packages/data/<pkg_id>``) is deliberately not part of a
point — rollback restores config/compose/code, never user data.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

from backend.services import packages_store
from backend.services.package_schema import PackageError, check_pkg_id

logger = logging.getLogger("ethos-nas.services.package_preupdate")

PREUPDATE_DIR: Path = packages_store.PACKAGES_ROOT / ".preupdate"

# AC ethos-packages#244: at most five points per package, oldest removed.
MAX_POINTS = 5

_UNSAFE_VERSION_RE = re.compile(r"[^A-Za-z0-9._+-]")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _point_root(pkg_id: str) -> Path:
    check_pkg_id(pkg_id)
    return PREUPDATE_DIR / pkg_id


def _hardlink_or_copy(src: str, dst: str) -> None:
    """Link the snapshot file; fall back to a copy across devices/edge cases."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _safe_version(version: object) -> str:
    text = _UNSAFE_VERSION_RE.sub("_", str(version or "unknown"))
    return text[:64] or "unknown"


def create_point(pkg_id: str, record: Optional[dict], app_dir: Path) -> dict:
    """Snapshot the pre-update state of ``pkg_id`` and return the point meta.

    Raises :class:`PackageError` when the snapshot cannot be taken — callers
    must not swap package directories without a restore point (AC1).
    """
    check_pkg_id(pkg_id)
    app_dir = Path(app_dir)
    if not app_dir.is_dir():
        raise PackageError(f"Package directory for {pkg_id!r} is missing — cannot snapshot", 500)
    root = _point_root(pkg_id)
    root.mkdir(parents=True, exist_ok=True)
    name = f"{int(time.time())}-v{_safe_version((record or {}).get('version'))}"
    point_dir = root / name
    if point_dir.exists():
        # Two updates within the same second — keep both points distinct.
        point_dir = root / f"{name}-{uuid.uuid4().hex[:6]}"
    app_snapshot = point_dir / "app"
    try:
        shutil.copytree(app_dir, app_snapshot, copy_function=_hardlink_or_copy, symlinks=True)
        (point_dir / "record.json").write_text(json.dumps(record or {}, indent=2), encoding="utf-8")
        meta = {
            "pkg_id": pkg_id,
            "name": point_dir.name,
            "version": (record or {}).get("version"),
            "package_name": (record or {}).get("name") or pkg_id,
            "created_at": _now_iso(),
        }
        (point_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except OSError as exc:
        shutil.rmtree(point_dir, ignore_errors=True)
        logger.error("Pre-update snapshot failed for %s: %s", pkg_id, exc, exc_info=True)
        raise PackageError(f"Could not create the pre-update snapshot for {pkg_id!r}: {exc}", 500) from exc
    _prune(pkg_id)
    logger.info("Pre-update point %s saved for %s (v%s)", pkg_id, point_dir.name, meta.get("version"))
    return meta


def _prune(pkg_id: str) -> None:
    """Keep the newest :data:`MAX_POINTS` points; drop the oldest (AC3)."""
    root = _point_root(pkg_id)
    try:
        points = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        logger.warning("Cannot list pre-update points of %s for pruning", pkg_id, exc_info=True)
        return
    for stale in points[: max(0, len(points) - MAX_POINTS)]:
        try:
            shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            logger.warning("Could not prune pre-update point %s", stale, exc_info=True)
            continue
        logger.info("Pruned pre-update point %s (cap %d per package)", stale.name, MAX_POINTS)


def list_points(pkg_id: Optional[str] = None) -> list[dict]:
    """Point metas, newest first — all packages, or one when ``pkg_id`` is set."""
    roots: list[Path] = []
    if pkg_id:
        root = _point_root(pkg_id)
        if root.is_dir():
            roots.append(root)
    elif PREUPDATE_DIR.is_dir():
        roots = sorted(p for p in PREUPDATE_DIR.iterdir() if p.is_dir())
    out: list[dict] = []
    for root in roots:
        try:
            entries = sorted(root.iterdir())
        except OSError:
            logger.warning("Cannot list pre-update points under %s", root, exc_info=True)
            continue
        for point_dir in entries:
            meta_path = point_dir / "meta.json"
            if not point_dir.is_dir() or not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("Skipping unreadable pre-update point %s", meta_path, exc_info=True)
                continue
            if not isinstance(meta, dict):
                continue
            meta.setdefault("pkg_id", root.name)
            meta.setdefault("name", point_dir.name)
            out.append(meta)
    out.sort(key=lambda m: str(m.get("name") or ""), reverse=True)
    return out


def load_point(pkg_id: str, name: str) -> dict:
    """Return ``{meta, record, app_dir, path}`` for one point, or raise 404/409."""
    check_pkg_id(pkg_id)
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise PackageError(f"Unknown pre-update point {name!r} for {pkg_id!r}", 404)
    root = _point_root(pkg_id)
    point_dir = root / name
    # Defence in depth: the resolved path must stay inside the package root.
    try:
        inside = point_dir.resolve().is_relative_to(root.resolve())
    except OSError:
        inside = False
    if not inside or not point_dir.is_dir() or not (point_dir / "meta.json").is_file():
        raise PackageError(f"Unknown pre-update point {name!r} for {pkg_id!r}", 404)
    try:
        meta = json.loads((point_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
        logger.warning("Pre-update point %s/%s has no readable meta.json", pkg_id, name, exc_info=True)
    try:
        record = json.loads((point_dir / "record.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
        logger.warning("Pre-update point %s/%s has no readable record.json", pkg_id, name, exc_info=True)
    if not isinstance(record, dict) or not record.get("id"):
        raise PackageError(f"Pre-update point {name!r} is incomplete (no record)", 409)
    app_dir = point_dir / "app"
    if not app_dir.is_dir():
        raise PackageError(f"Pre-update point {name!r} is incomplete (no app snapshot)", 409)
    return {"meta": meta, "record": record, "app_dir": app_dir, "path": point_dir}
