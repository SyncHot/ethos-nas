"""EthOS NAS — Gallery read-data sub-router (items / facets / meta / scan).

Extracted from `backend/routers/gallery.py` (#194, slice 3/3 of #22): the
read-side HTTP handlers live here so the main gallery router stays thin.
Included under the same `/api/gallery` prefix via `gallery.router.include_router(router)`
— the parent's path-scope dependency applies to every route below. Pure code
move — API responses are unchanged.

Filter/sort/facet computation lives in services/gallery_facets.py (#193) and
the index in services/gallery_index.py (#192); these handlers keep the HTTP
concerns only (auth, path scope, query parsing, thin delegation).

REST:
- GET  /items            — paginated media items (the main data API; private
                           items hidden unless view=private, which requires a
                           valid Private session)
- GET  /months           — per-month counts for the Timeline view
- GET  /geo              — bounded list of geo-tagged items for the map view
- GET  /cameras          — distinct camera make/model facet
- GET  /calendar         — per-day counts for the Calendar view
- GET  /meta?path=...    — on-demand file + EXIF metadata (session-gated for
                           private items)
- GET  /scan?paths=...   — legacy one-shot scan (compat with v1 UI)
"""

import asyncio
import logging
import os
from typing import List

from fastapi import APIRouter, HTTPException, Query, Request

from backend.routers.files import _sanitize
from backend.routers.gallery_private import (
    ENC_SUFFIX,
    _decrypt_to_tmp,
    _get_ps_token,
    _request_user,
    _request_user_strict,
    _require_priv_session,
    _rm_quiet,
    _session_for,
)
from backend.services import gallery_ml, path_scope, sharing_service, user_data
from backend.services.gallery_albums import _find_album, album_path_set, album_path_set_for
from backend.services.gallery_facets import (
    _apply_tail_filters,
    _apply_view_filters,
    _blurry_filter,
    _compute_calendar,
    _compute_cameras,
    _compute_geo,
    _compute_months,
    _scoped_items,
    _sort_items,
    _top_folders,
)
from backend.services.gallery_index import (
    IMAGE_EXTS,
    MEDIA_EXTS,
    VIDEO_EXTS,
    _ensure_fresh_index,
    _index_state,
    _is_allowed,
    _load_config_from,
    _library,
)

logger = logging.getLogger("ethos-nas.routers.gallery_data")

router = APIRouter()


def _load_config() -> dict:
    return _load_config_from(_library().config_store)


GEO_DEFAULT_LIMIT = 500
GEO_MAX_LIMIT = 2000


def _walk_folder_sync(base_path: str, include_videos: bool) -> List[dict]:
    """Small standalone walker for the legacy /scan endpoint (no state writes)."""
    results = []
    abs_path = os.path.abspath(os.path.expanduser(base_path))
    if not _is_allowed(abs_path) or not os.path.isdir(abs_path):
        return results
    try:
        for dirpath, dirnames, filenames in os.walk(abs_path, followlinks=False):
            dirnames[:] = [
                d for d in dirnames if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
            ]
            for fname in filenames:
                if fname.startswith("."):
                    continue
                ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
                if ext not in MEDIA_EXTS or (ext in VIDEO_EXTS and not include_videos):
                    continue
                full_path = os.path.join(dirpath, fname)
                try:
                    st = os.stat(full_path)
                except OSError:
                    continue
                results.append(
                    {
                        "name": fname,
                        "path": full_path,
                        "size": int(st.st_size),
                        "modified": round(float(st.st_mtime), 3),
                        "is_dir": False,
                        "file_type": "image" if ext in IMAGE_EXTS else "video",
                        "folder": dirpath,
                    }
                )
    except PermissionError:
        pass  # probe failure means 'not present'
    return results


def _is_allowed_read(abs_path: str) -> bool:
    """Own scope or a received share — for read-only gallery scans."""
    try:
        path_scope.sanitize_read(abs_path)
        return True
    except HTTPException:
        return False


@router.get("/items")
async def gallery_items(
    request: Request,
    folder: str = Query(default="", description="Restrict to this folder (recursive). Empty = whole library."),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=60, ge=1, le=200),
    sort: str = Query(default="", description="date_desc|date_asc|name_asc|size_desc (empty → config default)"),
    q: str = Query(default="", description="Case-insensitive filename/folder/camera search."),
    camera: str = Query(default="", description="Exact camera make/model (composes with q, unlike a merged q string)"),
    view: str = Query(default="", description="''=normal views (private items hidden) | 'private'=only private items"),
    day: str = Query(
        default="",
        description="'YYYY-MM-DD' — restrict to one local calendar day (effective date). Index-backed scopes only.",
    ),
    fav: str = Query(
        default="",
        description="'1' — only favorited items (within the current scope; private items still hidden without a session)",
    ),
    album: str = Query(
        default="",
        description="Album id — restrict to that album's items (private members stay hidden without a Private session)",
    ),
    owner: str = Query(default="", description="Read-only shared album: the album owner's username"),
    tag: str = Query(
        default="",
        description="Exact AI tag (case-insensitive) — only items whose cached suggestions contain it.",
    ),
    blurry: str = Query(
        default="",
        description=(
            "'1' — only low-sharpness items (scored via the Photos ML engine analysis pass; unscored items never match)"
        ),
    ),
):
    """Paginated media items straight from the index.

    Returns {total, offset, limit, items:[...], folders:[{path,name,count}]} —
    `folders` are facet children of the current selection (roots or folder).
    Lazy triggers a background rescan when the index is empty/stale and tells
    the client via the `stale` flag while one is in flight.

    view=private additionally requires an active Private session: pass the
    ps_token from /private-pin/verify as ?ps=… (a plain login is not enough).

    `owner` requires an album grant, ignores `folder`, forbids the private view
    and reads the owner's index; private/encrypted items are never returned.
    """
    caller = user_data.current_username()
    if owner and owner != caller:
        if not album:
            raise HTTPException(status_code=400, detail="album required for a shared view")
        if view == "private":
            raise HTTPException(status_code=403, detail="private items are not shared")
        if not sharing_service.allows_resource(caller, owner, "album", album):
            raise HTTPException(status_code=404, detail="unknown album")
        aset = album_path_set_for(owner, album)
        items = [
            it
            for it in (_library(owner).state["items"] or [])
            if it.get("path") in aset and not it.get("private") and not str(it.get("path") or "").endswith(ENC_SUFFIX)
        ]
        items = _apply_view_filters(items, q=q, camera=camera, fav=(fav == "1"))
        items = _apply_tail_filters(items, caller=caller, tag=tag, blurry=(blurry == "1"), day=day)
        total = len(items)
        ordered = _sort_items(items, sort or "date_desc")
        page = ordered[offset : offset + limit]
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [dict(it) for it in page],
            "folders": [],
            "stale": False,
            "owner": owner,
            "album": album,
        }

    if view == "private":
        ps_token = _get_ps_token(request)
        user = _request_user_strict(request)
        if not _session_for(ps_token, user):
            raise HTTPException(status_code=403, detail="pin_required")

    cfg = _load_config()
    roots = [f["path"] for f in cfg["folders"]]

    # Lazy: kick a background rescan if the index is empty/stale.
    _ensure_fresh_index()

    if not sort:
        sort = str(cfg["options"].get("sort", "date_desc"))
    include_videos = bool(cfg["options"].get("include_videos", True))

    # Ad-hoc folder (e.g. "Open in Gallery" from File Manager) that is not part
    # of the configured library → live scan instead of the index.
    if folder:
        abs_folder = os.path.abspath(os.path.expanduser(folder))
        under_root = any(abs_folder == r or abs_folder.startswith(r + os.sep) for r in roots)
        if not under_root and _is_allowed_read(abs_folder):
            loop = asyncio.get_running_loop()
            found = await loop.run_in_executor(None, _walk_folder_sync, abs_folder, include_videos)
            if not include_videos:
                found = [f for f in found if f["file_type"] != "video"]
            if q:
                ql = q.lower()
                found = [f for f in found if ql in f["name"].lower()]
            if blurry == "1":
                # Live-scanned items carry no sharpness scores → uniform
                # semantics: the filter matches nothing (never a 500).
                found = _blurry_filter(found)
            total = len(found)
            ordered = _sort_items([{**f, "type": f["file_type"]} for f in found], sort)
            page = ordered[offset : offset + limit]
            return {
                "total": total,
                "offset": offset,
                "limit": limit,
                "items": [dict(it) for it in page],
                "folders": [],
                "stale": False,
            }

    if folder and (not roots):
        return {"total": 0, "offset": offset, "limit": limit, "items": [], "folders": []}

    # Privacy scope: private items are hidden from normal views and only
    # visible in the dedicated Private section (view=private).
    scoped = _scoped_items(_index_state["items"] or [], folder, view == "private", include_videos)
    filtered = _apply_view_filters(
        scoped,
        q=q,
        camera=camera,
        fav=(fav == "1"),
        album_id=album,
        find_album=_find_album,
        album_paths=album_path_set,
    )
    filtered = _apply_tail_filters(filtered, caller=caller, tag=tag, blurry=(blurry == "1"), day=day)
    total = len(filtered)
    ordered = _sort_items(filtered, sort)
    page = ordered[offset : offset + limit]

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": [dict(it) for it in page],
        # Facets are children of the current folder (or of the library roots
        # at the top level) and reflect the active search/filters.
        "folders": _top_folders(filtered, roots, folder),
        "stale": bool(_index_state["scanning"]),
    }


@router.get("/months")
async def gallery_months(
    request: Request,
    folder: str = Query(default="", description="Restrict to this folder (recursive)."),
    q: str = Query(default="", description="Case-insensitive filename/folder/camera search."),
    camera: str = Query(default="", description="Exact camera make/model filter."),
    view: str = Query(default="", description="''=normal | 'private' (requires ps session)"),
    fav: str = Query(default="", description="'1' — only favorited items."),
    album: str = Query(default="", description="Album id filter."),
):
    """Per-month item counts for the Timeline view.

    Same scoping as /items (search, camera, favourites, album); months are
    keyed in local time so labels match what the grid shows. Newest month
    first.
    """
    if view == "private":
        ps_token = _get_ps_token(request)
        user = _request_user_strict(request)
        if not _session_for(ps_token, user):
            raise HTTPException(status_code=403, detail="pin_required")

    cfg = _load_config()
    include_videos = bool(cfg["options"].get("include_videos", True))
    scoped = _apply_view_filters(
        _scoped_items(_index_state["items"] or [], folder, view == "private", include_videos),
        q=q,
        camera=camera,
        fav=(fav == "1"),
        album_id=album,
        find_album=_find_album,
        album_paths=album_path_set,
    )
    return _compute_months(scoped)


@router.get("/geo")
async def gallery_geo(
    folder: str = Query(default="", description="Restrict to this folder (recursive). Empty = whole library."),
    limit: int = Query(
        default=GEO_DEFAULT_LIMIT, ge=1, le=GEO_MAX_LIMIT, description=f"Max items returned (1–{GEO_MAX_LIMIT})."
    ),
):
    """Geo-tagged items for the map view — straight from the index, bounded.

    Same scoping as the normal /items views: the caller's configured library
    only (router-level path scope + per-identity index), private and
    encrypted items are never returned. No new scanning — reuses the EXIF
    GPS already extracted at scan time (`media.lat`/`media.lon`).

    Returns {total, limit, stale, items:[{path,name,folder,taken,lat,lon,
    thumb}]} newest-first; `thumb` is a ready-to-use thumbnail URL.
    """
    _ensure_fresh_index()
    cfg = _load_config()
    include_videos = bool(cfg["options"].get("include_videos", True))
    scoped = _scoped_items(_index_state["items"] or [], folder, view_private=False, include_videos=include_videos)
    computed = _compute_geo(scoped, limit)
    return {
        "total": computed["total"],
        "limit": limit,
        "stale": bool(_index_state["scanning"]),
        "items": computed["items"],
    }


@router.get("/cameras")
async def gallery_cameras(
    request: Request,
    folder: str = Query(default="", description="Restrict to this folder (recursive)."),
    q: str = Query(default="", description="Case-insensitive filename/camera search."),
    view: str = Query(default="", description="''=normal | 'private' (requires ps session)"),
    fav: str = Query(default="", description="'1' — only favorited items."),
    album: str = Query(default="", description="Album id filter."),
):
    """Distinct camera make/model strings with counts, for the Camera facet.

    Returns [{camera, count}] sorted by count desc, then name asc.
    """
    if view == "private":
        ps_token = _get_ps_token(request)
        user = _request_user_strict(request)
        if not _session_for(ps_token, user):
            raise HTTPException(status_code=403, detail="pin_required")

    cfg = _load_config()
    include_videos = bool(cfg["options"].get("include_videos", True))
    scoped = _apply_view_filters(
        _scoped_items(_index_state["items"] or [], folder, view == "private", include_videos),
        q=q,
        fav=(fav == "1"),
        album_id=album,
        find_album=_find_album,
        album_paths=album_path_set,
    )
    return _compute_cameras(scoped)


@router.get("/calendar")
async def gallery_calendar(
    request: Request,
    month: str = Query(..., description="'YYYY-MM' — the month to render"),
    folder: str = Query(default="", description="Restrict to this folder (recursive)."),
    view: str = Query(default="", description="''=normal | 'private' (requires ps session)"),
    q: str = Query(default="", description="Case-insensitive name/folder/camera search."),
    camera: str = Query(default="", description="Exact camera make/model filter."),
    fav: str = Query(default="", description="'1' — only favorited items."),
    album: str = Query(default="", description="Album id filter."),
):
    """Per-day item counts for the Calendar view.

    Same scoping as /items (search, camera, favourites, album). Days are keyed
    in local time; each day carries up to three sample items so the UI can show
    mini-thumbnails without extra requests. Newest activity first within a day
    is irrelevant — samples keep date order (oldest first).
    """
    if view == "private":
        ps_token = _get_ps_token(request)
        user = _request_user_strict(request)
        if not _session_for(ps_token, user):
            raise HTTPException(status_code=403, detail="pin_required")

    cfg = _load_config()
    include_videos = bool(cfg["options"].get("include_videos", True))
    scoped = _apply_view_filters(
        _scoped_items(_index_state["items"] or [], folder, view == "private", include_videos),
        q=q,
        camera=camera,
        fav=(fav == "1"),
        album_id=album,
        find_album=_find_album,
        album_paths=album_path_set,
    )
    return _compute_calendar(scoped, month)


@router.get("/meta")
async def gallery_meta(request: Request, path: str = Query(...)):
    """File + EXIF metadata for one item (public, or session-gated private).

    Private items are decrypted to a 0600 temp file just long enough to read
    the EXIF header; no plaintext copy is persisted. Items in a shared album
    are readable through the normal read scope.
    """
    ap = path_scope.sanitize_read(path or "")
    loop = asyncio.get_running_loop()
    tmp = None
    try:
        is_priv = any(it.get("private") and it["path"] == ap for it in _index_state["items"])
        if is_priv:
            _user, key = _require_priv_session(request)
            enc = ap + ENC_SUFFIX
            if not os.path.isfile(enc):
                raise HTTPException(status_code=404, detail="Encrypted file missing")
            tmp = await loop.run_in_executor(None, _decrypt_to_tmp, enc, key, ap)
            src = tmp
        else:
            if not os.path.isfile(ap):
                raise HTTPException(status_code=404, detail="File not found")
            src = ap
        return await loop.run_in_executor(None, gallery_ml.read_meta, src, ap)
    finally:
        if tmp:
            _rm_quiet(tmp)


@router.get("/scan")
async def gallery_scan(
    paths: str = Query(default="", description="Comma-separated directories; empty → use saved config folders"),
):
    """Legacy one-shot recursive scan (used by the v1 UI and File Manager)."""
    cfg = _load_config()
    include_videos = bool(cfg["options"].get("include_videos", True))

    if paths.strip():
        raw_paths = [p.strip() for p in paths.split(",") if p.strip()]
    else:
        raw_paths = [f["path"] for f in cfg["folders"]]

    all_files = []
    for raw_path in raw_paths:
        try:
            sanitized = _sanitize(raw_path)
        except HTTPException:
            continue
        all_files.extend(_walk_folder_sync(sanitized, include_videos))

    seen = set()
    unique = []
    for f in sorted(all_files, key=lambda x: x["modified"], reverse=True):
        if f["path"] in seen:
            continue
        seen.add(f["path"])
        unique.append(f)
    # Keep the legacy flat array shape (v1 UI expects a bare JSON list).
    return unique
