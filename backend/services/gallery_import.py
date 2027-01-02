"""Gallery import service — Google Photos / Immich takeout importer with dedup.

Simplified implementation for parity ticket #686:
- Imports a ZIP or folder containing photos/videos.
- Places files under target folder by EXIF taken date (YYYY/MM/DD).
- Dedup by SHA-256 hash against existing library items.
- Generates a small import report.

The service is intentionally minimal and synchronous; progress/resume and
album mapping are omitted for the initial parity gate.
"""

import hashlib
import logging
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import List, Dict, Tuple

from PIL import Image

from backend.services import gallery_index, path_scope, user_data
from backend.services.gallery_index import MEDIA_EXTS, _extract_exif_meta

logger = logging.getLogger("ethos-nas.services.gallery_import")


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _existing_hashes(username: str) -> set:
    lib = gallery_index._library(username)
    hashes = set()
    for item in lib.state.get("items", []):
        p = item.get("path")
        if not p:
            continue
        try:
            if os.path.exists(p):
                hashes.add(_hash_file(Path(p)))
        except Exception:
            # unreadable file -> ignore for dedup
            continue
    return hashes


def _date_folder_for(path: Path) -> Tuple[str, float]:
    taken, _cam, _gps = _extract_exif_meta(str(path))
    if not taken:
        # fallback to file mtime
        try:
            taken = float(os.path.getmtime(path))
        except Exception:
            taken = 0.0
    import datetime

    dt = datetime.datetime.fromtimestamp(taken)
    sub = f"{dt.year:04d}/{dt.month:02d}/{dt.day:02d}"
    return sub, taken


def _is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTS


def import_takeout(source_path: str, target_folder: str, username: str) -> Dict:
    username = user_data.safe_username(username)
    # Validate target within scope
    try:
        target_abs = path_scope.sanitize(target_folder)
    except Exception as exc:
        raise ValueError(f"Target folder out of scope: {exc}")

    # Validate source_path within caller's scope
    src_abs = path_scope.sanitize(source_path)
    src = Path(src_abs)
    if not src.exists():
        raise FileNotFoundError(f"Source path not found: {source_path}")

    # Prepare working directory
    work_root = Path(tempfile.mkdtemp(prefix="ethos-import-"))
    try:
        if src.is_file() and zipfile.is_zipfile(src):
            logger.info("Extracting takeout zip %s", src)
            work_root_resolved = work_root.resolve()
            with zipfile.ZipFile(src) as z:
                # Validate and extract each member to prevent Zip Slip
                for member in z.infolist():
                    name = member.filename
                    if os.path.isabs(name):
                        raise ValueError(f"Unsafe zip entry (absolute path): {name}")
                    # Reject entries with path traversal components
                    if ".." in Path(name).parts:
                        raise ValueError(f"Unsafe zip entry (path traversal): {name}")
                    dest_path = (work_root / name).resolve()
                    if not dest_path.is_relative_to(work_root_resolved):
                        raise ValueError(f"Zip slip detected: {name}")
                    # Extract member safely
                    z.extract(member, work_root)
            walk_root = work_root
        elif src.is_dir():
            # Copy tree to work_root to avoid mutating source
            walk_root = work_root / "source"
            shutil.copytree(src, walk_root)
        else:
            raise ValueError("Source must be a zip file or directory")

        # Gather existing hashes for dedup
        existing = _existing_hashes(username)
        imported: List[Dict] = []
        skipped: List[Dict] = []
        errors: List[Dict] = []

        # Walk media files
        for root, dirs, files in os.walk(walk_root):
            for name in files:
                p = Path(root) / name
                if not _is_media(p):
                    continue
                try:
                    h = _hash_file(p)
                    if h in existing:
                        skipped.append({"path": str(p), "reason": "duplicate_hash", "hash": h})
                        continue

                    # Determine destination by EXIF date
                    sub, taken = _date_folder_for(p)
                    dest_dir = Path(target_abs) / sub
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = dest_dir / name

                    # Avoid name collision
                    if dest_path.exists():
                        # If same content, treat as duplicate
                        if _hash_file(dest_path) == h:
                            skipped.append({"path": str(p), "reason": "duplicate_file", "hash": h})
                            continue
                        # Otherwise rename
                        stem = dest_path.stem
                        suffix = dest_path.suffix
                        i = 1
                        while True:
                            cand = dest_dir / f"{stem}_{i}{suffix}"
                            if not cand.exists():
                                dest_path = cand
                                break
                            i += 1

                    shutil.copy2(p, dest_path)
                    imported.append({"src": str(p), "dest": str(dest_path), "hash": h, "taken": taken})
                    existing.add(h)
                except Exception as exc:
                    logger.warning("Import failed for %s: %s", p, exc)
                    errors.append({"path": str(p), "error": str(exc)})

        report = {
            "imported_count": len(imported),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
        }
        logger.info("Import finished: %d imported, %d skipped, %d errors", len(imported), len(skipped), len(errors))
        return report
    finally:
        # Cleanup temp work dir
        shutil.rmtree(work_root, ignore_errors=True)
