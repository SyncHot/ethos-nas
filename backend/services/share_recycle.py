"""Per-share recycle bin service.

Layout:
    <share_path>/.recycle/<item>          # item moved to recycle
    <share_path>/.recycle/<item>.meta.json # metadata

Metadata fields:
    original_path, trashed_name, deleted_at, is_dir, size, share_name

Retention and quota policies are per-share and stored in json_store
(settings.DATA_DIR/share_recycle.json).
"""

import json
import logging
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.services import json_store, shares_service
from backend.services.trash_service import _write_json_atomic, _item_size, _entry_size

logger = logging.getLogger("ethos-nas.services.share_recycle")

RECYCLE_DIR_NAME = ".recycle"
META_SUFFIX = ".meta.json"
STORE_NAME = "share_recycle.json"

def _store() -> json_store.Store:
    return json_store.get(settings.DATA_DIR / STORE_NAME, dict, version=1)

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _recycle_path_for_share(share_path: str) -> Path:
    return Path(share_path) / RECYCLE_DIR_NAME

def _find_share_for_path(path: str) -> str | None:
    """Return share name if path is inside a registered Samba share."""
    try:
        shares = shares_service.get_shares()
    except Exception:
        return None
    abs_path = os.path.abspath(path)
    for s in shares:
        sp = s.get("path")
        if not sp:
            continue
        sp_abs = os.path.abspath(sp)
        # path must be under share root
        if abs_path == sp_abs or abs_path.startswith(sp_abs + os.sep):
            return s["name"]
    return None

def _share_path_by_name(name: str) -> str | None:
    try:
        shares = shares_service.get_shares()
    except Exception:
        return None
    for s in shares:
        if s["name"] == name:
            return s["path"]
    return None

def _ensure_recycle_dir(share_path: str) -> Path:
    recycle = _recycle_path_for_share(share_path)
    recycle.mkdir(parents=True, exist_ok=True)
    # marker
    marker = recycle / ".namespace"
    if not marker.exists():
        _write_json_atomic(marker, {"share_path": share_path, "kind": "share_recycle"})
    return recycle

def _meta_path(item: Path) -> Path:
    return item.parent / f"{item.name}{META_SUFFIX}"

def _valid_item_name(name: str) -> str:
    if not name or "/" in name or "\\" in name or name in (".", "..", RECYCLE_DIR_NAME):
        raise ValueError("Invalid recycle item name")
    return name

def _name_taken(recycle_dir: Path, name: str) -> bool:
    return (recycle_dir / name).exists() or (recycle_dir / f"{name}{META_SUFFIX}").exists()

def reserve_dest(src: str, share_name: str) -> tuple[Path, dict]:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise ValueError(f"Share {share_name!r} not found")
    recycle_dir = _ensure_recycle_dir(share_path)
    base_name = os.path.basename(src.rstrip(os.sep)) or "item"
    dest = recycle_dir / base_name
    counter = 0
    while _name_taken(recycle_dir, dest.name):
        counter += 1
        dest = recycle_dir / f"{base_name}_{counter}"
    meta = {
        "original_path": src,
        "trashed_name": dest.name,
        "share_name": share_name,
        "share_path": share_path,
        "deleted_at": _now_iso(),
        "is_dir": os.path.isdir(src) and not os.path.islink(src),
        "size": _item_size(Path(src)),
    }
    return dest, meta

def finalize_move(dest: Path, meta: dict) -> dict:
    try:
        _write_json_atomic(_meta_path(dest), meta)
    except OSError as exc:
        logger.error("Share recycle: could not write metadata for %s: %s", dest, exc)
    return {"name": dest.name, "share_name": meta["share_name"], "original_path": meta["original_path"]}

def move_to_share_recycle(src: str, share_name: str | None = None) -> dict:
    if not share_name:
        share_name = _find_share_for_path(src)
    if not share_name:
        raise ValueError(f"Path {src!r} is not inside a known share")
    dest, meta = reserve_dest(src, share_name)
    try:
        shutil.move(src, str(dest))
    except Exception as exc:
        # cleanup partial
        import contextlib
        with contextlib.suppress(OSError):
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink(missing_ok=True)
        raise
    return finalize_move(dest, meta)

def resolve_item(share_name: str, name: str) -> tuple[Path, Path, dict]:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise FileNotFoundError(f"Share {share_name!r} not found")
    recycle_dir = _recycle_path_for_share(share_path)
    _valid_item_name(name)
    src = recycle_dir / name
    if not src.exists() and not src.is_symlink():
        raise FileNotFoundError(name)
    meta_file = _meta_path(src)
    meta = {}
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.debug("share_recycle: failed to parse meta for %s: %s", meta_file, e)
            # keep meta as empty dict
    return src, meta_file, meta

def list_items(share_name: str) -> dict:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise ValueError(f"Share {share_name!r} not found")
    recycle_dir = _recycle_path_for_share(share_path)
    if not recycle_dir.is_dir():
        return {"items": [], "total": 0}
    items = []
    for entry in recycle_dir.iterdir():
        if entry.name == ".namespace" or entry.name.endswith(META_SUFFIX):
            continue
        meta = {}
        meta_file = _meta_path(entry)
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        items.append({
            "name": entry.name,
            "original_path": meta.get("original_path", ""),
            "is_dir": bool(meta.get("is_dir", entry.is_dir())),
            "deleted_at": meta.get("deleted_at", ""),
            "size": meta.get("size", _item_size(entry)),
        })
    items.sort(key=lambda it: (it["deleted_at"], it["name"]), reverse=True)
    return {"items": items, "total": len(items)}

def empty(share_name: str) -> tuple[int, int]:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise ValueError(f"Share {share_name!r} not found")
    recycle_dir = _recycle_path_for_share(share_path)
    if not recycle_dir.is_dir():
        return 0, 0
    count = failed = 0
    for entry in list(recycle_dir.iterdir()):
        if entry.name == ".namespace" or entry.name.endswith(META_SUFFIX):
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            _meta_path(entry).unlink(missing_ok=True)
            count += 1
        except OSError as exc:
            logger.warning("Share recycle empty failed %s: %s", entry, exc)
            failed += 1
    return count, failed

def delete_item(share_name: str, name: str) -> str:
    src, meta_file, _ = resolve_item(share_name, name)
    if src.is_dir() and not src.is_symlink():
        shutil.rmtree(src)
    else:
        src.unlink(missing_ok=True)
    meta_file.unlink(missing_ok=True)
    return name

def restore_from_recycle(share_name: str, name: str) -> dict:
    src, meta_file, meta = resolve_item(share_name, name)
    original = meta.get("original_path")
    if not original:
        raise ValueError("Original path unknown")
    dest_path = Path(original)
    # Ensure parent exists
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        raise FileExistsError(f"Destination {original!r} already exists")
    try:
        shutil.move(str(src), str(dest_path))
    except Exception as exc:
        logger.error("Share recycle restore failed %s -> %s: %s", src, dest_path, exc)
        raise
    meta_file.unlink(missing_ok=True)
    return {"ok": True, "restored_to": str(dest_path)}

def sweep_retention(share_name: str, max_age_seconds: float) -> dict:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise ValueError(f"Share {share_name!r} not found")
    recycle_dir = _recycle_path_for_share(share_path)
    if not recycle_dir.is_dir():
        return {"removed": 0, "freed": 0}
    cutoff = datetime.now(timezone.utc).timestamp() - max_age_seconds
    removed = freed = 0
    for entry in list(recycle_dir.iterdir()):
        if entry.name == ".namespace" or entry.name.endswith(META_SUFFIX):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime >= cutoff:
            continue
        size = _entry_size(entry)
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            _meta_path(entry).unlink(missing_ok=True)
            removed += 1
            freed += size
        except OSError as exc:
            logger.warning("Share recycle retention failed %s: %s", entry, exc)
    return {"removed": removed, "freed_bytes": freed}

def usage(share_name: str) -> dict:
    share_path = _share_path_by_name(share_name)
    if not share_path:
        raise ValueError(f"Share {share_name!r} not found")
    recycle_dir = _recycle_path_for_share(share_path)
    if not recycle_dir.is_dir():
        return {"files": 0, "bytes": 0, "path": str(recycle_dir)}
    files = 0
    size = 0
    for entry in recycle_dir.iterdir():
        if entry.name == ".namespace" or entry.name.endswith(META_SUFFIX):
            continue
        files += 1
        size += _entry_size(entry)
    return {"share": share_name, "path": str(recycle_dir), "files": files, "bytes": size}