"""EthOS NAS — Gallery media-ops service (trash + favorites).

Extracted from `backend/routers/gallery.py` (#194, slice 3/3 of #22) so the
file/DB mutation logic follows the repo rule "new logic lives in
backend/services/" and the router keeps only endpoints + thin delegation.
Pure code move — API responses are unchanged.

What lives here:
- `trash_library_files` (POST /trash): moves selected media files into the
  caller's trash via trash_service, stricter than the generic Files trash —
  only regular image/video files inside a configured library folder. Private
  items are trashed as their <path>.ethos.enc ciphertext with metadata pointing
  at that filename (restoring the plaintext name would corrupt the photo).
  Removed paths are dropped from the in-memory index and the SQLite media rows.
- `set_favorites` (POST /favorite): flag-only star/unstar of indexed items;
  unknown paths come back in `failed` so the UI can retry after a rescan.
"""

import asyncio
import logging
import os
import sqlite3
import stat

from fastapi import HTTPException

from backend.services import trash_service
from backend.services.gallery_index import (
    IMAGE_EXTS,
    VIDEO_EXTS,
    _db_path,
    _index_state,
    _load_config_from,
    _library,
)
from backend.services.gallery_private import ENC_SUFFIX

logger = logging.getLogger("ethos-nas.services.gallery_media")


def _library_roots() -> list[str]:
    cfg = _load_config_from(_library().config_store)
    return [f["path"] for f in cfg.get("folders", [])]


async def trash_library_files(paths: list, owner: str) -> dict:
    """Move selected media files into the caller's trash (restorable from Files).

    Only regular files with an image/video extension that live inside a
    configured library folder are accepted — this is deliberately stricter
    than the generic /api/files/trash endpoint. Ownership comes from the JWT so
    Photos deletions land in the deleting account's own recycle bin.
    """
    roots = _library_roots()
    if not roots:
        raise HTTPException(status_code=400, detail="No library folders configured")
    allowed_exts = IMAGE_EXTS | VIDEO_EXTS
    removed: list[str] = []
    failed: list[dict] = []
    for p in paths[:500]:
        if not isinstance(p, str) or not p:
            continue
        ap = os.path.abspath(os.path.expanduser(p))
        if not any(ap == r or ap.startswith(r + os.sep) for r in roots):
            failed.append({"path": p, "error": "outside library"})
            continue
        ext = os.path.splitext(ap)[1].lower()
        if ext not in allowed_exts:
            failed.append({"path": p, "error": "not a media file"})
            continue
        src = ap
        try:
            st = os.stat(ap)
        except OSError:
            # Private item: the on-disk file is <path>.ethos.enc — trash that.
            if os.path.isfile(ap + ENC_SUFFIX):
                src = ap + ENC_SUFFIX
                try:
                    st = os.stat(src)
                except OSError:
                    failed.append({"path": ap, "error": "not found"})
                    continue
            else:
                failed.append({"path": ap, "error": "not found"})
                continue
        if not stat.S_ISREG(st.st_mode):
            failed.append({"path": ap, "error": "only regular files can be deleted"})
            continue
        # Private items are trashed as <name>.ethos.enc.  The metadata must
        # point at that encrypted filename — restoring the ciphertext under the
        # plain .jpg name would corrupt the photo and orphan it from the index.
        meta_original = ap + ENC_SUFFIX if src.endswith(ENC_SUFFIX) else ap
        try:
            # Photos/videos can be large and the recycle bin may live on another disk.
            await asyncio.to_thread(trash_service.move_to_trash, src, owner, meta_original)
        except (OSError, ValueError) as e:
            failed.append({"path": ap, "error": str(e)})
            continue
        removed.append(ap)
    if removed:
        rm = set(removed)
        _index_state["items"] = [it for it in _index_state["items"] if it["path"] not in rm]
        conn = sqlite3.connect(_db_path(), timeout=15.0)
        try:
            cur = conn.cursor()
            for ap in removed:
                cur.execute("DELETE FROM media WHERE path=?", (ap,))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "removed": len(removed), "failed": failed}


async def set_favorites(paths: list, favorite: bool) -> dict:
    """Star/unstar items (Favorites view). Flag only — no file changes.

    Paths must already be in the index; unknown paths come back in `failed`
    with 'not indexed yet' so the UI can retry after a rescan.
    """
    wanted: set[str] = set()
    for p in paths[:500]:
        if isinstance(p, str) and p:
            wanted.add(os.path.abspath(os.path.expanduser(p)))
    flag = bool(favorite)
    done: list[str] = []
    if wanted:
        conn = sqlite3.connect(_db_path(), timeout=15.0)
        try:
            cur = conn.cursor()
            # One parameterized lookup per candidate (≤500, PK index) — no
            # dynamic IN-list interpolation.
            indexed = {p for p in sorted(wanted) if cur.execute("SELECT 1 FROM media WHERE path=?", (p,)).fetchone()}
            if indexed:
                cur.executemany(
                    "UPDATE media SET favorite=? WHERE path=?", [(1 if flag else 0, p) for p in sorted(indexed)]
                )
                conn.commit()
            done = sorted(indexed)
        finally:
            conn.close()
    failed = [{"path": p, "error": "not indexed yet"} for p in sorted(wanted - set(done))]
    done_set = set(done)
    for it in _index_state["items"]:
        if it["path"] in done_set:
            it["favorite"] = flag
    return {"ok": True, "updated": len(done), "failed": failed}
