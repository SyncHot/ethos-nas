"""EthOS NAS — Files Media Router (HTTP endpoints)

REST:
- GET  /api/files/thumbnail?path&size        — image thumbnail (WebP, cached)
- GET  /api/files/video-thumbnail?path&size  — video frame (WebP, cached; 202 when queued)
- POST /api/files/video-cover                — capture a custom cover frame
- POST /api/files/warm-thumbnails?paths=     — pre-generate thumbnails in background

Split from routers/files.py (#199, parent #23). Behavior is identical to the
former in-file implementation: the render/ffmpeg engines live in
services/thumbnails.py and the sidecar-meta freshness rules in
services/media_cache.py; these endpoints stay thin. Reads use sanitize_read
(derived cache, received shares may thumbnail); video-cover writes go through
sanitize. _sanitize/_sanitize_read are imported from routers/files.py so the
scope rules stay defined in exactly one place.
"""

import asyncio
import logging
import os
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from backend.models import VideoCoverRequest
from backend.routers.files import _sanitize, _sanitize_read
from backend.services import media_cache, path_scope, task_registry
from backend.services.thumbnails import (
    VIDEO_THUMB_WIDTH,
    _VIDEO_EXTS,
    _VIDEO_THUMB_VERSION,
    _cover_is_fresh,
    _cover_master_file,
    _cover_slot_is_fresh,
    _grab_cover_frame_sync,
    _queue_video_thumb,
    _render_cover_to_cache,
    _render_image_thumb,
    _render_video_slot,
    _video_cache_base,
    _video_fallback_svg,
    _video_master_file,
    _video_master_is_fresh,
    _video_slot_file,
    _video_slot_is_fresh,
    _video_thumb_backoff,
)

logger = logging.getLogger("ethos-nas.routers.files_media")


class VideoThumbResponse(Response):
    """Response subclass with path attribute for pyright compatibility."""

    def __init__(self, *args, **kwargs):
        self.path = kwargs.pop("path", None)
        super().__init__(*args, **kwargs)


# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06).
_scope_request = path_scope.scope_request

router = APIRouter(dependencies=[Depends(_scope_request)])

# Derived-media caches (thumbnails, covers) live in services/media_cache.py —
# one sidecar-meta freshness rule for all of them.
THUMB_DIR = media_cache.THUMB_DIR
_ensure_thumb_dir = media_cache.ensure_thumb_dir
_make_thumb_key = media_cache.make_thumb_key
_cache_is_fresh = media_cache.cache_is_fresh
_write_thumb_meta = media_cache.write_thumb_meta
_probe_duration = media_cache.probe_duration

# Supported Pillow image types (excludes SVG which needs separate handling)
_PIL_OPENABLE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_RAW_EXTS = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2"}


# ── Image Thumbnail ───────────────────────────────────────────────────────────

_THUMB_SEM = asyncio.Semaphore(4)  # CPU-bound PIL renders at once
_THUMB_INFLIGHT: dict[str, asyncio.Task] = {}


@router.get("/thumbnail")
async def thumbnail(
    request: Request,
    path: str = Query(...),
    size: int = Query(150, ge=32, le=400),
):
    """Generate a square thumbnail of an image file as WebP.

    Caches thumbnails on disk at ``backend/data/thumbnails/`` keyed by
    MD5 of (absolute_path:size).  Cache validity is tracked via a sidecar
    meta file storing the source mtime+size, so cached thumbs are reused
    across server restarts and only regenerated when the source changes.

    The render runs in a worker thread and is de-duplicated per cache key, so a
    grid scroll that asks for the same thumb twice only cooks it once. Clients
    that append ``&v=<source mtime>`` (the gallery does) get a one-year
    immutable cache; unversioned callers get a short private cache instead.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    ext = Path(abs_path).suffix.lower()
    if ext in _RAW_EXTS:
        # RAW preview not yet generated — serve a placeholder thumbnail
        # to avoid empty tiles in the gallery grid.
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 100 100"><rect width="100" height="100" fill="#334155"/><text x="50" y="55" font-size="14" text-anchor="middle" fill="#cbd5e1">RAW</text></svg>'
        return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "private, max-age=600"})
    if ext not in _PIL_OPENABLE:
        # For non-Pillow formats (SVG etc.) serve original as fallback
        return FileResponse(abs_path)

    cache_file = THUMB_DIR / f"{_make_thumb_key(abs_path, size)}.webp"
    headers = (
        {"Cache-Control": "public, max-age=31536000, immutable"}
        if request.query_params.get("v")
        else {"Cache-Control": "private, max-age=600"}
    )

    # Return cached thumbnail if source hasn't changed
    if cache_file.exists() and _cache_is_fresh(cache_file, abs_path):
        return FileResponse(str(cache_file), media_type="image/webp", headers=headers)

    key = str(cache_file)

    async def _render() -> bool:
        async with _THUMB_SEM:
            return await asyncio.to_thread(_render_image_thumb, abs_path, size, cache_file)

    task = _THUMB_INFLIGHT.get(key)
    if task is None or task.done():
        spawned = task_registry.spawn(_render(), name="file-render")
        if spawned is None:
            # Registry shutting down: fall back to the original image.
            return FileResponse(abs_path)
        _THUMB_INFLIGHT[key] = spawned
        spawned.add_done_callback(lambda _t, k=key: _THUMB_INFLIGHT.pop(k, None))
        task = spawned
    try:
        await task
    except Exception as exc:
        logger.warning("Thumbnail generation failed for %s: %s", abs_path, exc)
        # Fallback to serving original file
        return FileResponse(abs_path)

    return FileResponse(str(cache_file), media_type="image/webp", headers=headers)


# ── Video Thumbnail ───────────────────────────────────────────────────────────


@router.get("/video-thumbnail")
async def video_thumbnail(
    path: str = Query(...),
    size: int = Query(320, ge=64, le=640),
    face: int = Query(1, ge=0, le=1),
) -> FileResponse | VideoThumbResponse:
    """Serve a cached video frame; enqueue extraction on a miss.

    One master frame per file is extracted by a bounded, niced background
    worker and every size is a cheap PIL downscale of it. A miss answers
    **202 Accepted** with ``Retry-After`` so the client re-requests instead of
    holding the connection; repeated failures back off exponentially per file.

    Args:
        path: Absolute filesystem path to the video file.
        size: Thumbnail width in pixels (64-640, default 320).
        face: 1 (default) allows the optional face-aware crop used by Photos;
            File Manager sends 0 and gets a plain frame from its own cache slot.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    ext = Path(abs_path).suffix.lower()
    if ext not in _VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Not a supported video format")

    use_face = bool(face)
    _ensure_thumb_dir()
    width = min(int(size), VIDEO_THUMB_WIDTH)

    # no-cache so a freshly captured cover shows up on the next grid load;
    # unchanged entries still answer as cheap 304s via If-Modified-Since.
    def _serve(p: Path) -> FileResponse:
        return FileResponse(str(p), media_type="image/webp", headers={"Cache-Control": "no-cache"})

    # Custom covers are authoritative and live in their own cache slot — the
    # automatic pipeline never writes there, so an in-flight or queued frame
    # extraction can't overwrite a user-picked cover.
    if _cover_is_fresh(abs_path):
        cover_file = THUMB_DIR / f"{_video_cache_base(abs_path)}_{_VIDEO_THUMB_VERSION}_cover_{width}.webp"
        if not _cover_slot_is_fresh(cover_file, abs_path):
            await asyncio.to_thread(_render_cover_to_cache, abs_path, width, cover_file)
        if cover_file.exists():
            return _serve(cover_file)
        resp = _video_fallback_svg(width)
        # Wrap to add path attribute for pyright
        wrapped = VideoThumbResponse(status_code=resp.status_code, headers=dict(resp.headers), path=str(cover_file))
        # Copy content
        wrapped.body = resp.body
        wrapped.media_type = resp.media_type
        return wrapped

    master = _video_master_file(abs_path, use_face)
    if not (master.exists() and _cache_is_fresh(master, abs_path)):
        backoff = _video_thumb_backoff(abs_path, use_face)
        if backoff is not None:
            if backoff.get("permanent"):
                # Hopeless source — show the generic tile instead of re-queueing
                # an ffmpeg attempt on every grid refresh.
                resp = _video_fallback_svg(width, cache="private, max-age=3600")
                wrapped = VideoThumbResponse(status_code=resp.status_code, headers=dict(resp.headers), path=str(master))
                wrapped.body = resp.body
                wrapped.media_type = resp.media_type
                return wrapped
            try:
                delay = int(float(backoff.get("next_try", 0)) - time.time())
            except (TypeError, ValueError):
                delay = 2
            return VideoThumbResponse(status_code=202, headers={"Retry-After": str(max(2, min(10, delay)))}, path=None)
        if not _queue_video_thumb(abs_path, use_face):
            # Worker pool saturated — ask the client to poll again shortly.
            return VideoThumbResponse(status_code=202, headers={"Retry-After": "5"}, path=None)
        return VideoThumbResponse(status_code=202, headers={"Retry-After": "2"}, path=None)

    if width >= VIDEO_THUMB_WIDTH:
        return _serve(master)

    slot = _video_slot_file(abs_path, width, use_face)
    if not _video_slot_is_fresh(slot, master, abs_path):
        ok = await asyncio.to_thread(_render_video_slot, master, abs_path, width, slot)
        if not ok:
            # The master is a usable thumbnail at any size.
            return _serve(master)
    return _serve(slot)


@router.post("/video-cover")
async def set_video_cover(body: VideoCoverRequest) -> dict:
    """Set a custom cover for a video file.

    Grabs the frame at time ``t`` (seconds, default 0) with ffmpeg and stores
    it as the full-resolution cover master in the thumbnail cache. From then
    on, every /video-thumbnail request for this file renders from that frame
    instead of the automatic ~10% grab — i.e. the captured frame becomes the
    cover shown for the file in Files (all sizes).

    The cover is tied to the current source file (mtime+size): if the video
    itself changes, it falls back to automatic generation again.
    """
    abs_path = _sanitize(body.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    ext = Path(abs_path).suffix.lower()
    if ext not in _VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Not a supported video format")

    try:
        t = max(0.0, float(body.t or 0))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid time") from exc

    duration = await asyncio.to_thread(_probe_duration, abs_path)
    if duration > 0 and t >= max(1.0, duration - 0.5):
        t = max(0.0, duration - 1.0)

    _ensure_thumb_dir()
    master = _cover_master_file(abs_path)
    tmp_file = Path(str(master) + ".tmp")
    try:
        await asyncio.to_thread(_grab_cover_frame_sync, abs_path, t, tmp_file, bool(body.left_half))
        if not (tmp_file.exists() and tmp_file.stat().st_size > 0):
            raise RuntimeError("empty frame")
        os.replace(tmp_file, master)
        _write_thumb_meta(master, abs_path)
    except subprocess.TimeoutExpired as exc:
        logger.warning("Cover capture timed out for %s", abs_path)
        tmp_file.unlink(missing_ok=True)
        raise HTTPException(status_code=502, detail="Could not capture cover (timeout)") from exc
    except Exception as exc:
        logger.warning("Cover capture failed for %s at %.2fs: %s", abs_path, t, exc)
        tmp_file.unlink(missing_ok=True)
        raise HTTPException(status_code=502, detail=f"Could not capture cover: {exc}") from exc

    return {"ok": True, "path": str(abs_path), "t": round(t, 3)}


@router.post("/warm-thumbnails")
async def warm_thumbnails(paths: str = Query(...)):
    """Pre-generate video thumbnails in the bounded background worker.

    Returns immediately with the number of jobs queued. Paths use the shared
    read scope (thumbs are derived cache, not writes); already-cached and
    backing-off files are skipped so a warm call never burns CPU twice.
    """
    accepted = 0
    for p in [p.strip() for p in paths.split(",") if p.strip()][:60]:
        try:
            abs_path = _sanitize_read(p)
            if not os.path.isfile(abs_path) or Path(abs_path).suffix.lower() not in _VIDEO_EXTS:
                continue
            if _video_master_is_fresh(abs_path):
                continue
            if _video_thumb_backoff(abs_path) is not None:
                continue
            if _queue_video_thumb(abs_path):
                accepted += 1
        except HTTPException:
            continue  # out of scope for this account — skip silently
        except Exception as exc:
            logger.warning("warm-thumbnails failed for %s: %s", p, exc)
    return {"ok": True, "accepted": accepted}
