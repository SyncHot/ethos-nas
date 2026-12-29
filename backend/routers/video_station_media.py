"""EthOS NAS — Videos offline downloads, subtitles and metadata endpoints (#197).

Split out of ``video_station.py`` to keep that module within the router size
budget. ``video_station.router`` includes this router, so the mounted API
surface (paths, methods, auth via ``path_scope.scope_request``) is unchanged;
the parent router's dependencies propagate to every route here.
"""

import asyncio
import logging
import os
import re

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse

# Shared path sanitizer from the File Manager router (delegates to
# services/path_scope.py, so the caller's identity is enforced here too).
from backend.routers.files import _sanitize, _sanitize_read
from backend.routers.video_station_models import (
    DownloadSettings,
    MetadataRefreshRequest,
    RenderRequest,
    SubtitleFetchRequest,
    SubtitleOffsetRequest,
)
from backend.services import subtitle_service, user_data, video_engine, video_library, video_render, video_station_store
from backend.services.metadata import service as metadata_service
from backend.services.metadata.base import MetadataConfigError

logger = logging.getLogger("ethos-nas.routers.video_station_media")

router = APIRouter()

_RENDER = video_render.MANAGER


# ── Offline downloads: finite MP4 render ────────────────────────────────────


@router.get("/download-settings")
async def get_download_settings() -> dict:
    """Default offline-download version for this account (shared by both UIs)."""
    options = video_station_store.load_config()["options"]
    return {
        "quality": options.get("download_quality", "auto"),
        "qualities": list(video_render.EXPORT_QUALITY_CHOICES),
        "bps": video_render.quality_bps(),
    }


@router.post("/download-settings")
async def set_download_settings(payload: DownloadSettings) -> dict:
    quality = (payload.quality or "").strip().lower()
    if quality not in video_engine.EXPORT_QUALITIES:
        raise HTTPException(status_code=400, detail="Unknown download quality")
    saved = video_station_store.set_download_quality(quality)
    return {"quality": saved, "qualities": list(video_render.EXPORT_QUALITY_CHOICES), "bps": video_render.quality_bps()}


@router.post("/exports", status_code=202)
async def create_export(payload: RenderRequest) -> dict:
    """Queue a compact MP4 for offline playback; ``q`` defaults to the account's
    ``download_quality``. Resolution + queueing live in services/video_render.py."""
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not video_engine.FFMPEG_BIN:
        raise HTTPException(status_code=503, detail="ffmpeg not available")
    try:
        job = await video_render.queue_render(
            owner=user_data.current_username(),
            abs_path=abs_path,
            info=await video_library.probe(abs_path),
            requested_quality=payload.q,
            audio_idx=payload.a,
            hevc=payload.hevc,
            cfg_options=video_station_store.load_config()["options"],
            engine=video_engine.ENGINE,
            ffmpeg_bin=video_engine.FFMPEG_BIN,
        )
    except video_render.RenderBusy as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "10"}) from exc
    except video_render.RenderLimit as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except video_render.RenderDiskError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    return job.public()


@router.get("/exports")
async def list_exports() -> dict:
    """This user's offline renders (newest first) plus the queue limits/defaults."""
    options = video_station_store.load_config()["options"]
    return {
        "jobs": [job.public() for job in _RENDER.list_for(user_data.current_username())],
        "defaults": {"quality": options.get("download_quality", "auto")},
        "limits": {
            "queued": video_render.MAX_QUEUED_PER_USER,
            "window": video_render.PREPARED_WINDOW,
            "ttl": video_render.TTL_SECONDS,
        },
    }


@router.get("/exports/{job_id}")
async def export_status(job_id: str) -> dict:
    try:
        return _RENDER.get(job_id, user_data.current_username()).public()
    except video_render.RenderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/exports/{job_id}/consumed")
async def consume_export(job_id: str) -> dict:
    """The device stored the file — free the NAS copy."""
    try:
        job = _RENDER.consume(job_id, user_data.current_username())
    except video_render.RenderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return job.public()


@router.delete("/exports/{job_id}")
async def delete_export(job_id: str) -> dict:
    """Cancel a running render or delete a finished file."""
    owner = user_data.current_username()
    try:
        job = _RENDER.get(job_id, owner)
    except video_render.RenderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if job.active:
        await _RENDER.cancel(job_id, owner)
    else:
        _RENDER.delete(job_id, owner)
    return {"ok": True}


@router.get("/exports/{job_id}/download")
async def download_export(job_id: str) -> FileResponse:
    """Serve the rendered MP4 with a friendly filename (Range works)."""
    owner = user_data.current_username()
    try:
        job = _RENDER.get(job_id, owner)
        path = _RENDER.download_path(job_id, owner)
    except video_render.RenderNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _RENDER.mark_delivered(job_id, owner)
    stem = os.path.splitext(os.path.basename(job.path))[0][:120] or "video"
    label = video_render.QUALITY_LABELS.get(job.quality, job.quality)
    return FileResponse(
        str(path), media_type="video/mp4", filename=f"{stem} ({label}).mp4", headers={"Cache-Control": "no-store"}
    )


# ── Subtitles ────────────────────────────────────────────────────────────────


@router.get("/subtitles")
async def subtitles(path: str = Query(...)) -> dict:
    """Sibling subtitle files (.srt/.vtt) next to the video."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return {"subtitles": await asyncio.to_thread(subtitle_service.sibling_subtitles, abs_path)}


@router.get("/subtitles/search")
async def subtitles_search(path: str = Query(...)) -> dict:
    """Search OpenSubtitles (503 without ETHOS_SUBTITLE_API_KEY; never logged)."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        results = await asyncio.to_thread(subtitle_service.search, abs_path)
    except subtitle_service.SubtitleNotConfigured:
        raise HTTPException(
            status_code=503, detail="Subtitle provider is not configured — set ETHOS_SUBTITLE_API_KEY"
        ) from None
    except subtitle_service.SubtitleError as exc:
        logger.error("Subtitle search failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"results": results, "provider": subtitle_service.PROVIDER_NAME}


@router.post("/subtitles/fetch")
async def subtitles_fetch(payload: SubtitleFetchRequest) -> dict:
    """Download one searched subtitle and return it as VTT (player caches it)."""
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        result = await asyncio.to_thread(subtitle_service.fetch, payload.id, abs_path)
    except subtitle_service.SubtitleNotConfigured:
        raise HTTPException(
            status_code=503, detail="Subtitle provider is not configured — set ETHOS_SUBTITLE_API_KEY"
        ) from None
    except subtitle_service.SubtitleError as exc:
        logger.error("Subtitle fetch failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"ok": True, **result}


@router.get("/subtitles/offset")
async def subtitles_offset_get(path: str = Query(...)) -> dict:
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    offset = subtitle_service.get_offset(abs_path)
    return {"path": path, "offset": offset}


@router.post("/subtitles/offset")
async def subtitles_offset_set(payload: SubtitleOffsetRequest) -> dict:
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    subtitle_service.set_offset(abs_path, payload.offset)
    return {"path": payload.path, "offset": payload.offset}


# ── Metadata + local artwork (Phase 9) ───────────────────────────────────────


def _meta_cfg() -> dict:
    """The metadata section of the caller's saved config."""
    return video_station_store.load_config().get("tmdb") or {}


@router.get("/tmdb/status")
@router.get("/metadata/status")
async def metadata_status() -> dict:
    """Metadata provider/key state + match counts (raw key never returned)."""
    return metadata_service.status(_meta_cfg())


@router.get("/metadata/test")
async def metadata_test() -> dict:
    """Check every configured source; keyless works without any API key."""
    return await asyncio.to_thread(metadata_service.test_providers, _meta_cfg())


@router.get("/tmdb/test")
async def tmdb_test_legacy() -> dict:
    """Legacy TMDB-only test used by package 2.0.x (keeps its 400 semantics)."""
    cfg = _meta_cfg()
    if not cfg.get("api_key", ""):
        raise HTTPException(status_code=400, detail="TMDB API key not configured — use a keyless source or add a key")
    return await asyncio.to_thread(metadata_service.test_providers, {**cfg, "provider": "tmdb"})


@router.post("/tmdb/refresh")
@router.post("/metadata/refresh")
async def metadata_refresh(payload: MetadataRefreshRequest | None = Body(default=None)) -> dict:
    """Fetch metadata for the library (batch) or one file (`path`); `force`
    re-queries cached entries. Artwork is cached locally; files are never moved."""
    cfg = video_station_store.load_config()
    disabled = metadata_service.disabled_reason(cfg)
    if disabled:
        raise HTTPException(status_code=400, detail=disabled)
    try:
        result = await metadata_service.refresh_library(
            cfg,
            path=_sanitize(payload.path) if payload and payload.path else None,
            force=bool(payload.force) if payload else False,
        )
    except MetadataConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(result, dict):
        # Package 2.0.x read `matched`/`updated`; keep them working.
        result.setdefault("matched", result.get("titles_matched", 0))
        result.setdefault("updated", result.get("titles_matched", 0))
    return result


@router.get("/tmdb/image")
@router.get("/metadata/image")
async def metadata_image(file: str = Query(...)) -> FileResponse:
    """Locally cached artwork from any provider (legacy TMDB dir included)."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", file):
        raise HTTPException(status_code=400, detail="Invalid image name")
    path = metadata_service.image_path(file)
    if not path:
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(
        str(path), media_type=metadata_service.image_media_type(path), headers={"Cache-Control": "max-age=604800"}
    )
