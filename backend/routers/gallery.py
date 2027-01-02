# pi-lens-disable
"""EthOS NAS — Gallery Router (v4, timeline-style indexing)

Library model: configured folders define the media library; a persistent
SQLite index (backend/data/gallery_index.db) is maintained by background
scans (first scan walks everything, later scans are incremental — size+mtime
diff). Images get their EXIF "taken" date at index time; videos use file
time. The grid data API serves paginated, sorted, filtered results straight
from the index.

Module layout (#194 split of #22) — this router keeps the HTTP handlers and
thin delegation only:
- Index                services/gallery_index.py (#192): library state, SQLite
                       gallery_index.db, EXIF, incremental rescan (size+mtime)
- Items data API       services/gallery_facets.py (#193): filter/sort/facet
                       computation; routers/gallery_data.py holds the read
                       handlers (/items /months /geo /cameras /calendar /meta
                       /scan)
- Albums               services/gallery_albums.py: albums.json store ops + CRUD
- Photos ML            services/gallery_ml.py (#157/#159/#177): faces, tags,
                       sharpness pass, per-file EXIF meta
- Media mutations      services/gallery_media.py: trash + favorites
- Private section      routers/gallery_private.py: PIN, at-rest encryption,
                       session-gated media (crypto in services/gallery_private.py)

REST (all under /api/gallery): config, mounts, browse, rescan-status, rescan,
sharpness-scan, trash, favorite, albums CRUD, faces, faces/name, tags — plus
the data and private sub-routers above. See each module's docstring for the
endpoint lists.

Private section security (PIN + at-rest encryption) — routers/gallery_private.py:
- POST /private-pin         — set a new PIN (first time) or change it; both
                              re-key all encrypted private files
- GET  /private-pin/status  — whether a PIN is configured
- POST /private-pin/verify  — check PIN, issue a short-lived Private session
- GET  /private-media       — decrypted bytes of one private item (session-gated)
- GET  /private-thumb       — on-the-fly WebP thumbnail (in-memory cache only)
- GET  /private-download    — the ENCRYPTED blob as an attachment

Re-exports below keep existing anchors stable: moments.py (_index_state,
_ensure_fresh_index, _load_config, _walk_folder_sync), files.py (_run_rescan),
share_links.py (get_album, album_public_paths) and the tests that poke
g._scan_root / g._db_connect / g._library / g._blurry_filter / g.ENC_SUFFIX /
gallery_mod._faces_visible.
"""

import asyncio
import logging
import os
import stat
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request  # noqa # pyright: ignore[reportMissingImports]
from pydantic import BaseModel, Field  # pyright: ignore[reportMissingImports]

# Shared path sanitizer (File Manager)
from backend.config import settings  # noqa: F401 — kept for anchor stability
from backend.routers import gallery_data, gallery_private
from backend.services import (
    gallery_albums,
    gallery_auto_albums,
    gallery_import,
    gallery_media,
    gallery_ml,
    photos_ml_service,
    task_registry,
    user_data,
)
from backend.services import path_scope

# Index subsystem (#192): per-account library state, SQLite schema + migrations,
# EXIF extraction and the incremental scan/rescan workers live in the service.
# Re-exported here so existing callers — moments.py (_index_state,
# _ensure_fresh_index), files.py (_run_rescan) and the tests that poke
# g._scan_root / g._db_connect / g._library — keep their anchors.
from backend.services.gallery_index import (  # noqa: F401
    AUTO_RESCAN_MIN_INTERVAL,
    DEFAULT_CONFIG,
    IMAGE_EXTS,
    MEDIA_EXTS,
    VIDEO_EXTS,
    _INDEX_LOCK,
    _Library,
    _config_signature,
    _db_connect,
    _db_path,
    _do_scan,
    _do_scan_scoped,
    _ensure_fresh_index,
    _extract_camera,
    _extract_exif_meta,
    _extract_taken_at,
    _gps_decimal,
    _index_state,
    _is_allowed,
    _library,
    _load_config_from,
    _load_library_index,
    _parse_exif_datetime,
    _probe_duration,
    _run_rescan,
    _scan_root,
)

# Facets subsystem (#193): filter/sort helpers and the facet computation of
# GET /items, /months, /geo, /cameras, /calendar live in the service; the
# data sub-router keeps the HTTP handlers. Re-exported so existing
# callers/tests that poke g._blurry_filter / g.BLURRY_SHARPNESS_MAX keep their
# anchors.
from backend.services.gallery_facets import (  # noqa: F401
    BLURRY_SHARPNESS_MAX,
    _apply_tail_filters,
    _apply_view_filters,
    _blurry_filter,
    _compute_calendar,
    _compute_cameras,
    _compute_geo,
    _compute_months,
    _day_range_local,
    _eff_date,
    _filter_items,
    _month_key_local,
    _scoped_items,
    _sort_items,
    _tag_filter,
    _top_folders,
)

# Private-section crypto constants (routers/gallery_private.py owns the
# handlers; these anchors stay on the main router for tests/callers).
from backend.services.gallery_private import ENC_SUFFIX, PIN_MIN_LEN, SESSION_TTL  # noqa: F401

# Albums public helpers (share_links.py imports them from this module).
from backend.services.gallery_albums import album_public_paths, get_album  # noqa: F401

# Data-sub-router anchors (moments.py imports _walk_folder_sync from here).
from backend.routers.gallery_data import _walk_folder_sync  # noqa: F401

# Photos-ML anchors (tests poke gallery_mod._faces_visible / g._read_meta).
from backend.services.gallery_ml import _faces_visible, _file_key, _read_meta, _sharpness_state  # noqa: F401

logger = logging.getLogger("ethos-nas.routers.gallery")

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

# Private section + read-data endpoints live in sub-router modules (#194) and
# are included here so they keep the /api/gallery prefix and this router's
# path-scope dependency.
router.include_router(gallery_private.router)
router.include_router(gallery_data.router)


def _load_config() -> dict:
    return _load_config_from(_library().config_store)


def _save_config(config: dict) -> None:
    _library().config_store.save(config)


def _public_config(cfg: dict) -> dict:
    """Config for API responses — never expose the PIN salt/hash to clients."""
    out = {**cfg}
    pin = cfg.get("private_pin") or {}
    out["private_pin"] = {"set": bool(pin.get("hash"))}
    return out


# ── Config endpoints ─────────────────────────────────────────────────────────


@router.get("/config")
async def gallery_get_config():
    """Return the saved gallery configuration (folders + display options)."""
    return _public_config(_load_config())


class GalleryFolderEntry(BaseModel):
    """A library folder; extra keys from newer clients are preserved for the
    settings UI but only `path` is used here."""

    model_config = {"extra": "allow"}
    path: str = Field(min_length=1, max_length=4096)


class GalleryConfigRequest(BaseModel):
    """Partial config: omit a key to keep the current value."""

    model_config = {"extra": "forbid"}
    folders: Optional[list[GalleryFolderEntry | str]] = None
    options: Optional[dict] = None


@router.post("/config")
async def gallery_save_config(payload: GalleryConfigRequest):
    """Save gallery folders and/or display options.

    Either key may be omitted to keep the current value. Folder paths are
    validated against the caller's path scope; invalid entries are dropped.
    Saving a changed folder set marks the index stale → next data call rescans.
    """
    username, role = path_scope.current_identity()
    if role != "admin":
        raise HTTPException(status_code=403, detail="Admin required to modify gallery config")
    cfg = _load_config()

    if payload.folders is not None:
        clean = []
        seen = set()
        for entry in payload.folders:
            raw = entry.path if isinstance(entry, GalleryFolderEntry) else entry
            if not raw:
                continue
            try:
                abs_path = path_scope.sanitize(str(raw))
            except HTTPException:
                logger.warning("Gallery config dropped out-of-scope folder: %r", raw)
                continue
            if not os.path.isdir(abs_path):
                logger.warning("Gallery config dropped invalid folder: %r", raw)
                continue
            if abs_path in seen:
                continue
            seen.add(abs_path)
            clean.append({"path": abs_path, "name": os.path.basename(abs_path.rstrip("/")) or "/"})
        cfg["folders"] = clean

    if payload.options is not None:
        for key in DEFAULT_CONFIG["options"]:
            if key in payload.options:
                cfg["options"][key] = payload.options[key]

    _save_config(cfg)
    # Folder set or media scope changed → force rescan so the index matches.
    # Fire-and-forget: a full walk can take minutes on big libraries and must
    # not hold this request open (_run_rescan is idempotent under its lock).
    if payload.folders is not None or "include_videos" in (payload.options or {}):
        task_registry.spawn(_run_rescan(), name="gallery-rescan")
    return {"ok": True, **_public_config(cfg)}


# ── Sidebar mount points + folder picker ─────────────────────────────────────


@router.get("/mounts")
async def gallery_mounts():
    """List top-level directories under / (mount points) for the sidebar.

    Returns [{path, name}] — system/pseudo filesystems are excluded.
    """
    skip = {"proc", "sys", "dev", "run", "boot", "efi", "snap", "lost+found"}
    username, role = path_scope.current_identity()

    def _mounts() -> List[dict]:
        out: List[dict] = []
        if role != "admin":
            # Non-admins only see the roots they can actually browse.
            for root in path_scope.allowed_roots(username, role):
                if os.path.isdir(root):
                    out.append({"path": root, "name": os.path.basename(root) or root})
            return out
        try:
            entries = sorted(os.listdir("/"), key=str.lower)
        except PermissionError:
            return out
        for name in entries:
            if name.startswith(".") or name in skip:
                continue
            full = f"/{name}"
            try:
                st = os.stat(full)
            except OSError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            if not _is_allowed(full):
                continue
            out.append({"path": full, "name": name})
        return out

    # /proc and /sys make os.listdir + stat on "/" slow enough to be visible.
    return await asyncio.to_thread(_mounts)


@router.get("/browse")
async def gallery_browse(
    path: str = Query(default="/", description="Directory to browse for subfolders"),
):
    """List immediate subdirectories of a given path (public — no file contents)."""
    abs_path = os.path.abspath(os.path.expanduser(path or "/"))
    _username, role = path_scope.current_identity()

    if abs_path == "/" and role != "admin":
        return []  # non-admins start at their own roots, never the filesystem root
    if not _is_allowed(abs_path) and abs_path != "/":
        return []
    if not os.path.isdir(abs_path):
        return []

    def _subdirs() -> List[dict]:
        try:
            entries = sorted(os.listdir(abs_path), key=str.lower)
        except PermissionError:
            return []
        out = []
        for name in entries:
            if name.startswith("."):
                continue
            full = os.path.join(abs_path, name)
            if not os.path.isdir(full):
                continue
            if abs_path == "/" and not _is_allowed(full):
                continue
            out.append({"name": name, "path": full})
        return out

    return await asyncio.to_thread(_subdirs)


# ── Rescan status / trigger ──────────────────────────────────────────────────


@router.get("/rescan-status")
async def gallery_rescan_status():
    """Index size / scanning flag — lightweight UI status indicator."""
    cfg = _load_config()
    items = _index_state["items"] or []
    lib = _library()
    return {
        "items": len(items),
        "private_items": sum(1 for it in items if it.get("private")),
        "favorites": sum(1 for it in items if it.get("favorite")),
        "scanning": bool(_index_state["scanning"]),
        "dirs_walked": _index_state["progress"]["dirs"],
        "added": _index_state["progress"].get("added", 0),
        "changed": _index_state["progress"].get("changed", 0),
        "removed": _index_state["progress"].get("removed", 0),
        "scanned_at": _index_state["scanned_at"],
        "folders": [f["path"] for f in cfg["folders"]],
        # Sharpness analysis pass (#177) — the Photos UI drives its progress
        # row (core/progress.js) from these two fields.
        "sharpness_scanning": bool(lib.state.get("sharpness_scanning")),
        "sharpness_progress": dict(gallery_ml.sharpness_state(lib)),
    }


@router.post("/rescan")
async def gallery_rescan():
    """Start (or report existing) background rescan of all configured folders."""
    async with _INDEX_LOCK:
        if not _index_state["scanning"]:
            task_registry.spawn(_run_rescan(), name="gallery-rescan")
    return {"ok": True, "accepted": len(_load_config()["folders"])}


# ── Sharpness analysis pass trigger (#177) — worker in services/gallery_ml.py ─


@router.post("/sharpness-scan")
async def gallery_sharpness_scan() -> dict:
    """Start (or report) the background sharpness analysis pass (#177).

    Scores unscored library photos through the Photos ML engine and persists
    the result in the index (feeds /items?blurry=1). Idempotent: a second call
    while a pass runs reports the existing one. Progress is readable from
    /rescan-status (sharpness_scanning / sharpness_progress). With the engine
    package absent the pass aborts gracefully — nothing crashes and the blurry
    filter simply stays empty until the engine is available.
    """
    return await gallery_ml.start_sharpness_scan(
        user_data.current_username(), task_registry.spawn, role=path_scope.current_identity()[1]
    )


# ── Photos ML explicit scan + status (#405) — workers in services/gallery_ml.py ─


@router.post("/ml/scan")
async def gallery_ml_scan() -> dict:
    """Explicitly feed the library's visible photos to the Photos ML engine.

    Idempotent analysis trigger (#405): pushes every private-free, unencrypted,
    in-scope image to the engine's face scan and starts the sharpness pass
    regardless of the feed outcome. 503 ``engine_unavailable`` when the engine
    package is absent/not running, 409 ``scan_busy`` when a scan is already
    running; an empty library answers ok with fed=0. Progress is readable from
    GET /ml/status.
    """
    username, role = path_scope.current_identity()
    return await gallery_ml.start_ml_scan(username, role, task_registry.spawn)


@router.get("/ml/status")
async def gallery_ml_status() -> dict:
    """Photos-ML progress snapshot: engine availability, face-scan job state,
    sharpness pass progress and scored/unscored analysis counters (#405).
    Degrades to ``engine.available=false`` when the engine package is absent.
    """
    return await gallery_ml.ml_status()


# ── Trash + favorites (file/DB ops in services/gallery_media.py) ─────────────


class GalleryTrashRequest(BaseModel):
    paths: list[str] = []


@router.post("/trash")
async def gallery_trash(body: GalleryTrashRequest, request: Request) -> dict:
    """Move selected media files into the caller's trash (restorable from Files).

    Only regular files with an image/video extension that live inside a
    configured library folder are accepted — this is deliberately stricter
    than the generic /api/files/trash endpoint. Ownership comes from the JWT so
    Photos deletions land in the deleting account's own recycle bin.
    """
    payload = getattr(request.state, "current_user", None) or {}
    owner = str(payload.get("username") or "default")
    return await gallery_media.trash_library_files(body.paths, owner)


class GalleryFavoriteRequest(BaseModel):
    paths: list[str] = []
    favorite: bool = True


@router.post("/favorite")
async def gallery_set_favorite(body: GalleryFavoriteRequest) -> dict:
    """Star/unstar items (Favorites view). Flag only — no file changes.

    Paths must already be in the index; unknown paths come back in `failed`
    with 'not indexed yet' so the UI can retry after a rescan.
    """
    return await gallery_media.set_favorites(body.paths, body.favorite)


# ── Albums (P0.8) — store ops + CRUD in services/gallery_albums.py ───────────


class AlbumCreateRequest(BaseModel):
    name: str = ""


class AlbumPathsRequest(BaseModel):
    paths: list[str] = []


@router.get("/albums")
async def gallery_list_albums(owner: str = Query(default="")) -> dict:
    """Album list with live counts.

    `owner` switches to a read-only shared view: only albums explicitly granted
    to the caller by that account are returned, each tagged `shared: true`.
    """
    return gallery_albums.list_albums(user_data.current_username(), owner)


@router.post("/albums")
async def gallery_create_album(body: AlbumCreateRequest) -> dict:
    return await gallery_albums.create_album(body.name)


@router.delete("/albums/{album_id}")
async def gallery_delete_album(album_id: str) -> dict:
    return await gallery_albums.delete_album(album_id)


@router.post("/albums/{album_id}/add")
async def gallery_album_add(album_id: str, body: AlbumPathsRequest) -> dict:
    """Add items to an album. Only indexed paths are accepted; the rest come
    back in `failed` so the UI can retry after a rescan."""
    return await gallery_albums.add_paths(album_id, body.paths)


@router.post("/albums/{album_id}/remove")
async def gallery_album_remove(album_id: str, body: AlbumPathsRequest) -> dict:
    return await gallery_albums.remove_paths(album_id, body.paths)


# ── Auto albums (ML facets) ─────────────────────────────────────────────────────


@router.get("/auto-albums")
async def gallery_auto_albums_list() -> dict:
    """List auto-generated albums (faces/geo/time)."""
    username = user_data.current_username()
    return await gallery_auto_albums.list_auto_albums(username)


@router.post("/auto-albums/refresh")
async def gallery_auto_albums_refresh() -> dict:
    """Refresh auto-album suggestions (e.g. after rescan)."""
    username = user_data.current_username()
    return await gallery_auto_albums.refresh_auto_albums(username)


@router.post("/auto-albums/reject")
async def gallery_auto_albums_reject(album_id: str = Query(...)) -> dict:
    """Reject / remove a suggested auto-album (persists rejection)."""
    username = user_data.current_username()
    return await gallery_auto_albums.reject_auto_album(username, album_id)


# ── Faces + tags (Photos ML engine domain in services/gallery_ml.py) ─────────


class GalleryFaceNameRequest(BaseModel):
    cluster_id: int = Field(description="Engine cluster id from GET /faces")
    name: str = Field(
        default="", max_length=photos_ml_service.NAME_MAX_LEN, description="Person name; empty string removes the name"
    )


@router.get("/faces")
async def gallery_faces() -> dict:
    """Face clusters for the caller's library, merged with persisted names.

    Returns {engine:{available}, clusters:[...]} — biggest clusters first.
    Private/encrypted/out-of-scope members are filtered out; when the engine
    package is not installed or not running the response degrades to
    {"engine":{"available":false},"clusters":[]}.
    """
    return await gallery_ml.faces_response()


@router.post("/faces/name")
async def gallery_faces_name(body: GalleryFaceNameRequest) -> dict:
    """Name/rename a face cluster; an empty `name` removes the name.

    The cluster is resolved server-side from the engine's current clusters (the
    client never supplies member paths), only visible members are persisted, and
    the name survives rescans/restarts via per-user faces.json. 503 when the
    engine is unreachable, 404 for an unknown or fully-private cluster.
    """
    return await gallery_ml.set_cluster_name(body.cluster_id, body.name)


@router.get("/tags")
async def gallery_tags(path: str = Query(..., description="Absolute path of the photo to tag")) -> dict:
    """AI tag suggestions for one photo — cache-first, engine on miss.

    Returns {path, tags, cached, computed_at}. Private-flagged and .ethos.enc
    items are never exposed (404 — same rule as /faces); out-of-scope paths are
    rejected by path_scope. 503 engine_unavailable when the engine is
    unreachable and nothing valid is cached.
    """
    return await gallery_ml.tag_suggestions(path)


class GalleryImportRequest(BaseModel):
    source_path: str
    target_folder: str


@router.post("/import")
async def gallery_import_start(body: GalleryImportRequest) -> dict:
    """Import Google Photos / Immich takeout (zip or folder) into gallery.

    Files are placed under target_folder by EXIF taken date (YYYY/MM/DD).
    Duplicate files by SHA-256 hash are skipped.
    """
    username = user_data.current_username()
    report = gallery_import.import_takeout(body.source_path, body.target_folder, username)
    # Trigger rescan so imported files appear in index
    from backend.services.gallery_index import _run_rescan

    task_registry.spawn(_run_rescan(), name="gallery-rescan-after-import")
    return {"ok": True, "report": report}
