"""EthOS NAS — Videos router: thin HTTP layer for the media library (#197).

Request models, path-scope gates and one-line delegations to the service
layer: `video_station_store` (config/resume/My List), `video_library` (walk,
ffprobe, thumbnails — #195), `video_transcode` (live fMP4 pipe — #196),
`video_hls` (bounded HLS sessions), `subtitle_service` (OpenSubtitles).
Offline downloads, subtitles and metadata endpoints live in
`video_station_media` and are included below, so the mounted API surface is
unchanged; the route decorators here are the contract.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Query, Request  # noqa
from fastapi.responses import FileResponse, Response

# Shared path sanitizer from the File Manager router (delegates to
# services/path_scope.py, so the caller's identity is enforced here too).
from backend.routers import video_station_media
from backend.routers.files import _sanitize, _sanitize_read
from backend.routers.video_station_models import HlsRequest, ListUpdate, ResumeRequest, VideoConfigRequest
from backend.services import path_scope, user_data
from backend.services import video_engine, video_hls, video_library, video_station_store, video_transcode
from backend.services.metadata import service as metadata_service

# Store helpers moved to services/video_station_store.py (#197); the private
# names below are re-exported unchanged — tests and legacy callers import them
# from the router module.
from backend.services.metadata.service import sanitize_config as _sanitize_tmdb  # noqa: F401
from backend.services.video_station_store import (  # noqa: F401
    CONFIG_SCHEMA,
    DEFAULT_CONFIG,
    config_store as _config_store,
    load_config as _load_config,
    resolve_playback_quality as _resolve_playback_quality,
    sanitize_options as _sanitize_options,
    save_config as _save_config,
)

logger = logging.getLogger("ethos-nas.routers.video_station")


def _detect_client_profile(request: Request) -> str:
    if not request:
        return "desktop"
    ua = (request.headers.get("user-agent") or "").lower()
    if "mobile" in ua or "android" in ua or "iphone" in ua or "ipad" in ua:
        return "phone"
    if "smart-tv" in ua or "tv" in ua or "hbbtv" in ua:
        return "tv"
    if "electron" in ua or "mozilla" in ua:
        # desktop browsers
        return "desktop"
    return "browser"


router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

# Offline downloads, subtitles and metadata (#197 split — same router object,
# so main.py's mount and the auth dependency are unchanged).
router.include_router(video_station_media.router)

# Shared engine singletons (one cached HW probe serves every Videos endpoint);
# the module-level names below are what tests patch.
FFMPEG_BIN = video_engine.FFMPEG_BIN
FFPROBE_BIN = video_engine.FFPROBE_BIN
_ENGINE = video_engine.ENGINE
_HLS = video_hls.MANAGER


def _playback_mode(info: dict, abs_path: str) -> str:
    """How the browser should get this file (see services/video_engine.py)."""
    return video_engine.select_playback_mode(info, abs_path, ffmpeg_available=bool(FFMPEG_BIN))


def _engine_status_payload(hw: dict) -> dict:
    return {
        "ffmpeg": bool(FFMPEG_BIN),
        "ffprobe": bool(FFPROBE_BIN),
        "qsv": hw.get("encoder") == "qsv",  # kept for older clients
        "vaapi": hw.get("encoder") == "vaapi",
        "encoder": hw.get("encoder"),
        "hw": hw,
        "active_transcodes": video_engine.LIMITER.snapshot(),
    }


# ── Library config & engine state ────────────────────────────────────────────


@router.get("/config")
async def get_config() -> dict:
    """Saved root folders + display/playback options (auto-seeds the home)."""
    return video_station_store.config_view()


@router.post("/config")
async def set_config(payload: VideoConfigRequest) -> dict:
    """Save root folders + display/playback options (partial patches merge)."""
    username, role = path_scope.current_identity()
    if role != "admin":
        raise HTTPException(status_code=403, detail="Admin required to modify video config")
    return video_station_store.save_config_payload(payload.roots, payload.options, payload.tmdb)


@router.get("/status")
async def status(refresh: bool = False) -> dict:
    """Media-engine capabilities for the settings UI (`?refresh=1` re-probes)."""
    return _engine_status_payload(await _ENGINE.status(refresh=refresh))


# ── Browsing & library ───────────────────────────────────────────────────────


@router.get("/browse")
async def browse(path: str | None = Query(default=None)) -> dict:
    """Subdirectory picker (restricted to allowed roots)."""
    base = os.path.abspath(os.path.expanduser(path)) if path else None
    if base is None:
        # Top level of every root the caller may use.
        username, role = path_scope.current_identity()
        roots = list(path_scope.allowed_roots(username, role))
        return {"roots": await asyncio.to_thread(video_library.root_folder_entries, roots)}
    if not video_station_store.is_allowed_read(base):
        raise HTTPException(status_code=403, detail="Path outside allowed roots")
    if not os.path.isdir(base):
        raise HTTPException(status_code=404, detail="Folder not found")
    try:
        folders = await asyncio.to_thread(video_library.subdir_names, base)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Permission denied") from exc
    return {"path": base, "parent": os.path.dirname(base), "folders": folders}


@router.get("/library")
async def library(
    path: str | None = Query(default=None), q: str = Query(default=""), refresh: bool = Query(default=False)
) -> dict:
    """Folder listing (single level) or the bounded 'All Videos' walk."""
    if not path:
        return await video_library.walk_all_cached(video_station_store.load_config()["roots"], q, refresh=refresh)
    return await asyncio.to_thread(video_library.list_dir, path, q)


@router.get("/home")
async def home(limit: int = Query(default=12, ge=1, le=50)) -> dict:
    """Jellyfin-style home rows from one bounded walk over all roots."""
    listing = await video_library.walk_all_cached(video_station_store.load_config()["roots"])
    return video_library.home_payload(listing.get("videos", []), video_station_store.load_resume_map(), limit)


@router.get("/bootstrap")
async def bootstrap(limit: int = Query(default=12, ge=1, le=50)) -> dict:
    """One call for the app shell: config + engine + home + roots + resume + list."""
    cfg = video_station_store.load_config()
    listing = await video_library.walk_all_cached(cfg["roots"])
    resumes = video_station_store.load_resume_map()
    username, role = path_scope.current_identity()
    metadata_service.schedule_auto_fetch(username, cfg, listing.get("videos", []))
    return {
        "config": {
            **cfg,
            "tmdb": video_station_store.mask_tmdb(cfg.get("tmdb") or {}),
            "allowed_roots": list(path_scope.allowed_roots(username, role)),
        },
        "status": _engine_status_payload(await _ENGINE.status()),
        "home": video_library.home_payload(listing.get("videos", []), resumes, limit),
        "roots": cfg.get("roots", []),
        "folders": listing.get("folders", []),
        "total": len(listing.get("videos", [])),
        "truncated": bool(listing.get("truncated")),
        "resume": resumes,
        "list": video_station_store.load_list_paths(),
    }


# ── Playback: raw stream, live transcode pipe, HLS sessions ────────────────


@router.get("/stream")
async def stream(path: str = Query(...)) -> FileResponse:
    """Range-capable raw file streaming; undecodable files belong on /transcode."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(abs_path, media_type=video_engine.stream_media_type(abs_path))


@router.get("/transcode")
async def transcode(
    request: Request = None,  # pyright: ignore[reportArgumentType]
    path: str = Query(...),
    t: float = Query(default=0.0, ge=0),
    a: int = Query(default=0, ge=0),
    q: str | None = Query(default=None),
    acodec: str = Query(default="aac"),
):
    """Live remux/transcode pipe for files the browser can't play directly.

    `t` = start offset in seconds; `a` = audio track index; `q` = quality
    preset — without it the account's saved default applies (#161). Command
    construction and streaming plumbing live in services/video_transcode.py
    (#196); this endpoint only resolves the request.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not FFMPEG_BIN:
        raise HTTPException(status_code=503, detail="ffmpeg not available")
    info = await video_library.probe(abs_path)
    mode = _playback_mode(info, abs_path)
    if mode == "direct":
        mode = "remux"  # defensive: nothing to fix, but remux is still safe
    duration = float(info.get("duration") or 0)
    start = max(0.0, t)
    if duration and start >= duration - 1:
        start = max(0.0, duration - 2)  # don't start inside the final GOP
    cfg_options = video_station_store.load_config()["options"]
    client_profile_key = _detect_client_profile(request) if request else "desktop"
    client_profiles = cfg_options.get("client_profiles", {})
    profile = client_profiles.get(client_profile_key, {}) if request else {}
    # Apply per-client profile overrides
    if profile:
        direct_play = bool(profile.get("direct_play"))
        if direct_play and mode == "transcode":
            # For desktop direct-play preference, try remux if possible
            if video_engine.copy_video_ok(info):
                mode = "remux"
        # Override quality preset based on profile if no explicit q
        profile_quality = profile.get("quality")
        if profile_quality in video_engine.QUALITY_PRESETS and not q:
            q = profile_quality
        # Enforce max height via quality preset selection
        max_height = profile.get("max_height")
        if max_height:
            # If profile limits height, ensure quality preset respects it
            # Fast preset max_height 720, balanced 1080, etc.
            # Keep q as is, but log profile usage
            logger.info(
                "Client profile %s applied | max_height=%s quality=%s", client_profile_key, max_height, q or "default"
            )
    # Log hw encode detection per client
    engine_status = await _ENGINE.status()
    hw_encoder = engine_status.get("encoder")
    logger.info(
        "Transcode request | client=%s profile=%s mode=%s hw_encoder=%s",
        client_profile_key,
        client_profile_key,
        mode,
        hw_encoder or "none",
    )
    return await video_transcode.stream(
        ffmpeg_bin=FFMPEG_BIN,
        abs_path=abs_path,
        info=info,
        start=start,
        mode=mode,
        track_idx=a,
        quality=video_station_store.resolve_playback_quality(q),
        audio_bitrate=cfg_options["audio_bitrate"],
        acodec=acodec if acodec in video_engine.AUDIO_CODECS else "aac",
        engine=_ENGINE,
        hardware_decode_pref=bool(cfg_options.get("hardware_decode", True)),
    )


@router.post("/hls")
async def start_hls(
    payload: HlsRequest,
    request: Request = None,  # pyright: ignore[reportArgumentType]
) -> dict:
    """Start a bounded fMP4 HLS session for non-direct media (mobile-friendly)."""
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not FFMPEG_BIN:
        raise HTTPException(status_code=503, detail="ffmpeg not available")
    info = await video_library.probe(abs_path)
    mode = _playback_mode(info, abs_path)
    if mode == "direct":
        raise HTTPException(status_code=400, detail="This file can be streamed directly")
    # 4K HDR z tonemapowaniem nie ma szans na żywo na tym CPU — zamiast sesji,
    # która nigdy nie nadąży, mówimy wprost: plik trzeba przygotować offline.
    refusal = video_engine.live_transcode_refusal(info, mode, video_engine.HDR_LIVE_MAX_HEIGHT)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    duration = float(info.get("duration") or 0)
    start = max(0.0, float(payload.t))
    if duration and start >= duration - 1:
        start = max(0.0, duration - 2)
    cfg_options = video_station_store.load_config()["options"]
    client_profile_key = _detect_client_profile(request) if request else "desktop"
    client_profiles = cfg_options.get("client_profiles", {})
    profile = client_profiles.get(client_profile_key, {}) if request else {}
    # Log hw detection per client
    engine_status = await _ENGINE.status()
    hw_encoder = engine_status.get("encoder")
    logger.info(
        "HLS start | client=%s profile=%s mode=%s hw_encoder=%s",
        client_profile_key,
        client_profile_key,
        mode,
        hw_encoder or "none",
    )
    # Apply per-client profile quality override
    q = payload.q
    if profile:
        profile_quality = profile.get("quality")
        if profile_quality in video_engine.QUALITY_PRESETS and not q:
            q = profile_quality
        logger.info(
            "Client profile %s applied for HLS | max_height=%s quality=%s",
            client_profile_key,
            profile.get("max_height"),
            q or "default",
        )
    try:
        result = await video_hls.start_session(
            owner=user_data.current_username(),
            abs_path=abs_path,
            info=info,
            mode=mode,
            quality=video_station_store.resolve_playback_quality(q),
            audio_bitrate=cfg_options["audio_bitrate"],
            acodec=payload.acodec if payload.acodec in video_engine.AUDIO_CODECS else "aac",
            track_idx=payload.a,
            start=start,
            engine=_ENGINE,
            ffmpeg_bin=FFMPEG_BIN,
        )
    except video_hls.HlsLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "5"}) from exc
    except video_hls.HlsStartError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    result["playlist"] = f"/api/videos/hls/{result['session']}/index.m3u8"
    return result


@router.get("/hls/{sid}/index.m3u8")
async def hls_playlist(sid: str, request: Request) -> Response:
    """Serve the rewritten playlist (segment URIs keep ?token= for API keys)."""
    session = await _HLS.get(sid, user_data.current_username())
    if not session:
        raise HTTPException(status_code=404, detail="Stream session not found")
    try:
        text = await asyncio.to_thread(session.playlist.read_text, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Playlist is not ready") from exc
    body = video_hls.rewrite_playlist(text, request.query_params.get("token"))
    return Response(content=body, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})


@router.api_route("/hls/{sid}/stop", methods=["POST", "DELETE"])
async def stop_hls(sid: str) -> dict:
    if not await _HLS.stop(sid, user_data.current_username()):
        raise HTTPException(status_code=404, detail="Stream session not found")
    return {"ok": True}


@router.get("/hls/{sid}/{name}")
async def hls_segment(sid: str, name: str) -> FileResponse:
    session = await _HLS.get(sid, user_data.current_username())
    if not session:
        raise HTTPException(status_code=404, detail="Stream session not found")
    if session.failed:
        # Enkoder padł w trakcie: 404 wygląda dla hls.js jak brak pliku i mieli
        # w miejscu. 410 z powodem pozwala UI pokazać prawdziwą przyczynę.
        raise HTTPException(status_code=410, detail=session.failure_detail())
    target = video_hls.segment_path(session, name)
    if target is None:
        raise HTTPException(status_code=404, detail="Segment not found")
    return FileResponse(str(target), media_type="video/mp4", headers={"Cache-Control": "no-store"})


# ── Resume positions & My List ───────────────────────────────────────────────


@router.get("/resume")
async def get_resume(path: str = Query(...)) -> dict:
    entry = video_station_store.load_resume_map().get(_sanitize(path))
    if not entry:
        return {"resume": None}
    return {"resume": {k: entry[k] for k in ("time", "duration", "updated_at") if k in entry}}


@router.get("/resume/all")
async def get_resume_all() -> dict:
    """Whole resume map in one request (progress bars on cards)."""
    return {"resumes": video_station_store.load_resume_map()}


@router.post("/resume")
async def set_resume(payload: ResumeRequest) -> dict:
    await video_station_store.set_resume_position(_sanitize(payload.path), payload.time, payload.duration)
    return {"ok": True}


@router.delete("/resume")
async def clear_resume(path: str = Query(...)) -> dict:
    """Remove a title from Continue Watching without touching the file."""
    video_station_store.clear_resume_position(_sanitize(path))
    return {"ok": True}


@router.get("/list")
async def get_list() -> dict:
    """Per-user My List (server-side so web and Android agree)."""
    return {"paths": video_station_store.load_list_paths()}


@router.post("/list")
async def set_list(payload: ListUpdate) -> dict:
    abs_path = _sanitize(payload.path)
    if payload.add and not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if payload.add:
        return {"paths": video_station_store.add_list_path(abs_path)}
    return {"paths": video_station_store.remove_list_path(abs_path)}


@router.delete("/list")
async def delete_list(path: str = Query(...)) -> dict:
    return {"paths": video_station_store.remove_list_path(_sanitize(path))}


# ── Thumbnails & probe info ──────────────────────────────────────────────────


@router.get("/thumbnail")
async def thumbnail(
    path: str = Query(...),
    w: int = Query(default=480, ge=160, le=1280),
    # t >= 0 → klatka z tego momentu (podgląd przy przewijaniu); cache co 5 s.
    t: float = Query(default=-1.0),
):
    """One-frame JPEG via ffmpeg, disk-cached; 404 when ffmpeg is missing."""
    abs_path = _sanitize_read(path)
    out_file = await video_library.thumbnail_file(abs_path, w, t)
    return FileResponse(str(out_file), media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})


@router.get("/info")
async def info(path: str = Query(...)) -> dict:
    """ffprobe metadata (duration, resolution, codecs, bitrate) + file size."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    result = await video_library.probe(abs_path)
    try:
        result["size"] = os.stat(abs_path).st_size
    except OSError:
        pass  # file vanished between probe and stat — size is optional
    mode = _playback_mode(result, abs_path)
    result["playback_mode"] = mode
    result["needs_transcode"] = mode != "direct"
    # Effective playback preset for clients building transcode/HLS URLs (#161).
    result["quality"] = video_station_store.resolve_playback_quality(None)
    st = _ENGINE.cached_status() or {}
    decode = st.get("decode") or {}
    result["engine"] = {
        "mode": mode,
        "encoder": st.get("encoder") if mode == "transcode" else None,
        "hw_decode_capable": bool(decode.get("vaapi") or decode.get("qsv")),
        "probed": bool(st),
    }
    return {"info": result}
