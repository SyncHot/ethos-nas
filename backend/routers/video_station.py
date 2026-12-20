"""EthOS NAS — Videos router (media library, thumbnails, streaming).

Library model:
- Configured root folders (any allowed location) define the video library.
  Saved to backend/data/video_station_config.json via GET/POST /config.
- Browsing is live (no index): GET /library walks a folder on demand;
  "All Videos" (empty path) does a bounded recursive walk over all roots.

REST:
- GET  /api/videos/config            — saved root folders + display/playback options
- POST /api/videos/config            — save root folders + display/playback options
- GET  /api/videos/bootstrap         — config + engine + home + roots + resume + My List
- GET  /api/videos/status            — ffmpeg/ffprobe + VA-API/QSV/software capabilities
- GET  /api/videos/browse?path=...   — subdirectories for the folder picker
- GET  /api/videos/library?path=&q=  — folders + videos under a path (or all)
- GET  /api/videos/stream?path=...   — Range-capable raw file streaming
- POST /api/videos/hls               — start a bounded fMP4 HLS remux/transcode session
- GET  /api/videos/hls/{sid}/…       — playlist/segments (owner-checked)
- POST|DELETE /api/videos/hls/{sid}/stop
- GET  /api/videos/transcode?path=&t=&a=&q=
  `q` is optional: without it the account's saved playback preset applies
  (options.quality, default balanced — see _resolve_playback_quality).
  Legacy live fragmented-MP4 pipe (fallback / older clients). The server picks
  the lightest path that works:
    remux     — video copied losslessly (-c:v copy), audio → AAC only when needed.
    transcode — full re-encode (VA-API/QSV when available, libx264 otherwise) +
                hardware decode when the per-file probe accepts it + AAC audio.
- GET  /api/videos/subtitles?path=.. — sibling .srt/.vtt files for a video
- GET  /api/videos/subtitles/search?path=.. — OpenSubtitles candidates (#160)
- POST /api/videos/subtitles/fetch — download+cache one searched subtitle
- GET  /api/videos/download-settings — default offline-download version (per user)
- POST /api/videos/download-settings — save the default version
- POST /api/videos/exports           — queue an offline MP4 render (many allowed)
- GET  /api/videos/exports           — queue + stage + defaults + limits
- GET  /api/videos/exports/{id}      — one job (poll while it renders)
- POST /api/videos/exports/{id}/consumed — device stored it → free the NAS copy
- DELETE /api/videos/exports/{id}    — cancel a queued/rendering job or delete a file
- GET  /api/videos/exports/{id}/download — finished MP4 (Range, attachment)
- GET  /api/videos/resume?path=...   — saved playback position (or null)
- POST /api/videos/resume            — save/clear playback position
- DELETE /api/videos/resume?path=... — remove from Continue Watching
- GET  /api/videos/list              — per-user My List paths
- POST /api/videos/list              — add/remove a path
- DELETE /api/videos/list?path=...   — remove a path
- GET  /api/videos/thumbnail?path=.  — ffmpeg frame grab, disk-cached (404 w/o ffmpeg)
- GET  /api/videos/info?path=...     — ffprobe metadata, disk-cached
- GET  /api/videos/metadata/status   — provider/keyless state + match counts
- POST /api/videos/metadata/refresh  — fetch metadata (batch or one file) with
                                       Cinemeta/TVmaze (keyless) or TMDB
- GET  /api/videos/metadata/image    — locally cached poster/backdrop
- GET  /api/videos/tmdb/*            — legacy aliases kept for Android 1.4.x
"""

import asyncio
import json
import logging
import os
import re
import shutil
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

# Shared path sanitizer from the File Manager router (delegates to
# services/path_scope.py, so the caller's identity is enforced here too).
from backend.config import settings
from backend.routers.files import _sanitize, _sanitize_read
from backend.services import (
    path_scope,
    task_registry,
    user_data,
    video_engine,
    video_hls,
    video_library,
    video_render,
    video_transcode,
)
from backend.services import subtitle_service
from backend.services.metadata import service as metadata_service
from backend.services.metadata.base import MetadataConfigError

logger = logging.getLogger("ethos-nas.routers.video_station")

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


# ── Request models (TODO.md P1-09) ──────────────────────────────────────────


class VideoConfigRequest(BaseModel):
    """Library config. Roots/options/tmdb are sanitised by the handler — unknown
    keys from newer clients are ignored rather than rejected."""

    model_config = {"extra": "ignore"}
    roots: list[str] = Field(default_factory=list)
    options: dict = Field(default_factory=dict)
    tmdb: dict | None = None


class ResumeRequest(BaseModel):
    """Playback position for one file (numbers may arrive as strings)."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=4096)
    time: float = 0
    duration: float = 0


class MetadataRefreshRequest(BaseModel):
    """Batch refresh (no path) or a single file; `force` re-queries cache."""

    model_config = {"extra": "forbid"}
    path: str | None = Field(default=None, max_length=4096)
    force: bool = False


SUBTITLE_EXTS = {".srt", ".vtt"}


def _config_store():
    """Per-user library config (roots/options/TMDB), never shared."""
    return user_data.user_store("video_station_config.json", version=1)


def _resume_store():
    """Per-user playback positions, keyed by absolute file path."""
    return user_data.user_store("video_station_resume.json")


DEFAULT_CONFIG = {
    "roots": [],
    "options": {
        "sort": "name",
        "view": "grid",
        # Transcode presets (see QUALITY_PRESETS): full re-encode only happens
        # when the browser can't decode the video codec itself.
        "quality": "balanced",
        # AAC bitrate used for remux/transcode audio (AC3/EAC3/DTS → AAC).
        "audio_bitrate": "192k",
        # Preferred audio track language (ISO 639-2, e.g. "pol", "eng");
        # empty = first track in the file.
        "preferred_audio_lang": "",
        # Auto-attach a sibling .srt/.vtt when playing.
        "auto_subtitles": True,
        # Series: start the next episode automatically on end.
        "autoplay_next": True,
        # Decode with VA-API/QSV when the probe says the codec is supported;
        # falls back to software automatically per file.
        "hardware_decode": True,
        # Default version for offline downloads. "auto" is the fastest safe
        # path: copy the file when the phone can play it, otherwise a small fast
        # encode (see video_engine.resolve_quality).
        "download_quality": "auto",
    },
    # Metadata (Phase 6/9) — display-only metadata + locally cached artwork.
    # The section keeps its historical `tmdb` name for API compatibility, but
    # `provider` can be keyless (Cinemeta/TVmaze), auto, TMDB or off. api_key is
    # masked in GET /config; an empty value on POST keeps the stored key and
    # `clear_key` removes it explicitly.
    "tmdb": {"api_key": "", "auto_fetch": True, "language": "pl-PL", "provider": "auto"},
}

QUALITY_PRESETS = video_engine.QUALITY_PRESETS

# Per-user config schema. 2 = download_quality default moved from 480p to auto.
CONFIG_SCHEMA = 2

# Offline-export versions. "high" is playback-only (source-resolution encode).
EXPORT_QUALITIES = video_engine.EXPORT_QUALITIES

AUDIO_BITRATES = video_engine.AUDIO_BITRATES

# Najwyższe HDR, jakie ten NAS potrafi transkodować na żywo. Powyżej tego
# tonemapowanie w CPU schodzi poniżej 0,5x realtime (mierzone na N150:
# 4K HDR10/DV = 0,16x), więc sesja HLS tylko by wisiała.
HDR_LIVE_MAX_HEIGHT = 1440


def _safe_int(value) -> int:
    """``int()`` bez wyjątku — ffprobe/metadane bywają ``None`` lub tekstem."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


FFMPEG_BIN = shutil.which("ffmpeg")
# Audio codecs browsers decode natively inside <video>. Anything else (AC3/EAC3/
# DTS/TrueHD — common in movie rips) must be transcoded to AAC.
BROWSER_AUDIO_OK = video_engine.BROWSER_AUDIO_OK
# Video codecs browsers reliably decode. HEVC/AV1/MPEG-4 etc. get re-encoded
# to H.264 so playback works everywhere.
BROWSER_VIDEO_OK = video_engine.BROWSER_VIDEO_OK
# Containers the browser can demux directly in <video>.
STREAMABLE_EXTS = video_engine.STREAMABLE_EXTS


def _playback_mode(info: dict, abs_path: str) -> str:
    """How the browser should get this file (see services/video_engine.py)."""
    return video_engine.select_playback_mode(
        info,
        abs_path,
        ffmpeg_available=bool(FFMPEG_BIN),
    )


def _needs_transcode(info: dict, abs_path: str) -> bool:
    """Kept for API compatibility (Android app): True when the file must go
    through /transcode instead of raw /stream."""
    return _playback_mode(info, abs_path) != "direct"


FFPROBE_BIN = shutil.which("ffprobe")

_ENGINE = video_engine.HardwareProbe(FFMPEG_BIN, FFPROBE_BIN)
_HLS = video_hls.MANAGER
_RENDER = video_render.MANAGER

_resume_lock = asyncio.Lock()


# ── Config persistence ────────────────────────────────────────────────────────


def _sanitize_tmdb(tmdb_cfg, prev=None) -> dict:
    """Validate the metadata section; partial patches keep previous values."""
    return metadata_service.sanitize_config(tmdb_cfg, prev)


def _mask_tmdb(tmdb_cfg: dict) -> dict:
    """Config-safe view of the metadata section (raw key never leaves the server)."""
    return metadata_service.mask_config(tmdb_cfg)


def _sanitize_options(options: dict) -> dict:
    """Merge unknown/invalid values back to defaults; whitelist-validate the rest."""
    base = {**DEFAULT_CONFIG["options"]}
    if isinstance(options, dict):
        for k in base:
            v = options.get(k)
            if v is None:
                continue
            if (
                (k == "quality" and v in QUALITY_PRESETS)
                or (k == "audio_bitrate" and v in AUDIO_BITRATES)
                or (k == "download_quality" and v in EXPORT_QUALITIES)
            ):
                base[k] = v
            elif k in ("sort", "view") and isinstance(v, str) and v:
                base[k] = v[:32]
            elif k == "preferred_audio_lang" and isinstance(v, str):
                base[k] = v.strip().lower()[:8]
            elif k in ("auto_subtitles", "autoplay_next", "hardware_decode"):
                base[k] = bool(v)
    return base


def _load_config() -> dict:
    data = _config_store().load()
    if not isinstance(data, dict) or not data:
        return json.loads(json.dumps(DEFAULT_CONFIG))
    roots = [r for r in (data.get("roots") or []) if isinstance(r, str) and _is_allowed(r)]
    cfg = {
        "roots": roots,
        "options": _sanitize_options(data.get("options") or {}),
        "tmdb": _sanitize_tmdb(data.get("tmdb")),
    }
    # One-time: the old shipped download default was 480p. "auto" is strictly
    # faster (a copy when the phone can play the file), so the default moves
    # once; an explicit choice made after this migration is never touched.
    if int(data.get("schema") or 1) < CONFIG_SCHEMA:
        if cfg["options"].get("download_quality") == "tiny":
            cfg["options"]["download_quality"] = "auto"
        _save_config(cfg)
    return cfg


def _save_config(config: dict) -> None:
    _config_store().save({**config, "schema": CONFIG_SCHEMA})


def _resolve_playback_quality(q: str | None) -> str:
    """Effective transcode preset for a request (#161).

    Resolution order: an explicit valid `q` wins; otherwise the account's
    saved default (``options.quality``, persisted per user via /config);
    anything invalid or missing falls back to ``balanced``. `_load_config`
    already whitelist-sanitises the stored value, so a corrupt store can
    never leak an unknown preset into ffmpeg arguments.
    """
    if q in QUALITY_PRESETS:
        return q
    try:
        saved = str((_load_config()["options"].get("quality") or "")).strip().lower()
    except Exception:  # noqa: BLE001 — a broken store must not block playback
        logger.error("Could not read saved video quality preset; using balanced", exc_info=True)
        return "balanced"
    return saved if saved in QUALITY_PRESETS else "balanced"


def _is_allowed(abs_path: str) -> bool:
    """True when the caller's own path scope accepts `abs_path`."""
    try:
        path_scope.sanitize(abs_path)
        return True
    except HTTPException:
        return False


def _is_allowed_read(abs_path: str) -> bool:
    """Own scope or a received share — for read-only browsing endpoints."""
    try:
        path_scope.sanitize_read(abs_path)
        return True
    except HTTPException:
        return False


# ── Resume positions ──────────────────────────────────────────────────────────


def _load_resume_map() -> dict:
    data = _resume_store().load()
    return data if isinstance(data, dict) else {}


def _save_resume_map(m: dict) -> None:
    _resume_store().save(m)


def _list_store():
    """Per-user My List (server-side so web and Android agree)."""
    return user_data.user_store("video_station_list.json")


def _load_list_paths() -> list[str]:
    data = _list_store().load()
    paths = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths, list):
        return []
    return [p for p in paths if isinstance(p, str)][:2000]


# ── REST endpoints ────────────────────────────────────────────────────────────


@router.get("/config")
async def get_config() -> dict:
    cfg = _load_config()
    username, role = path_scope.current_identity()
    # Auto-seed with the current user's home on first run so the app is not empty.
    if not cfg["roots"]:
        home = path_scope.home_dir(username)
        if home and _is_allowed(home):
            cfg["roots"] = [home]
    return {
        **cfg,
        "allowed_roots": list(path_scope.allowed_roots(username, role)),
        "tmdb": _mask_tmdb(cfg.get("tmdb") or {}),
    }


@router.post("/config")
async def set_config(payload: VideoConfigRequest) -> dict:
    roots_in = payload.roots
    options_in = payload.options
    roots = []
    for raw in roots_in:
        if not isinstance(raw, str):
            continue
        try:
            root = path_scope.sanitize(raw)
        except HTTPException:
            continue
        if os.path.isdir(root):
            roots.append(root)
    prev = _load_config()
    # Partial patches keep the other settings: a client that only changes `sort`
    # must not silently reset the download version or hardware decode.
    merged_options = {**(prev.get("options") or {}), **(options_in or {})}
    cfg = {
        "roots": roots,
        "options": _sanitize_options(merged_options),
        "tmdb": _sanitize_tmdb(payload.tmdb, prev.get("tmdb")),
    }
    _save_config(cfg)
    return {**cfg, "tmdb": _mask_tmdb(cfg["tmdb"])}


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


@router.get("/status")
async def status(refresh: bool = False) -> dict:
    """Media-engine capabilities for the settings UI (HW probe is cached).

    `?refresh=1` forces a fresh GPU probe — handy after installing a driver or
    fixing device permissions without bouncing the whole service.
    """
    hw = await _ENGINE.status(refresh=refresh)
    return _engine_status_payload(hw)


@router.get("/browse")
async def browse(path: str | None = Query(default=None)) -> dict:
    """Subdirectory picker (restricted to allowed roots)."""
    base = os.path.abspath(os.path.expanduser(path)) if path else None
    if base is None:
        # Top level of every root the caller may use.
        username, role = path_scope.current_identity()
        roots = list(path_scope.allowed_roots(username, role))
        return {"roots": await asyncio.to_thread(video_library.root_folder_entries, roots)}

    if not _is_allowed_read(base):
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
    path: str | None = Query(default=None),
    q: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict:
    """Folder listing (single level) or the bounded 'All Videos' walk."""
    if not path:
        cfg = _load_config()
        return await video_library.walk_all_cached(cfg["roots"], q, refresh=refresh)
    return await asyncio.to_thread(video_library.list_dir, path, q)


@router.get("/home")
async def home(limit: int = Query(default=12, ge=1, le=50)) -> dict:
    """Jellyfin-style home rows computed from one bounded walk over all roots."""
    cfg = _load_config()
    listing = await video_library.walk_all_cached(cfg["roots"])
    return video_library.home_payload(listing.get("videos", []), _load_resume_map(), limit)


@router.get("/bootstrap")
async def bootstrap(limit: int = Query(default=12, ge=1, le=50)) -> dict:
    """One call for the app shell: config + engine + home + roots + resume + list."""
    cfg = _load_config()
    listing = await video_library.walk_all_cached(cfg["roots"])
    resumes = _load_resume_map()
    hw = await _ENGINE.status()
    username, role = path_scope.current_identity()
    _schedule_auto_metadata(username, cfg, listing.get("videos", []))
    return {
        "config": {
            **cfg,
            "tmdb": _mask_tmdb(cfg.get("tmdb") or {}),
            "allowed_roots": list(path_scope.allowed_roots(username, role)),
        },
        "status": _engine_status_payload(hw),
        "home": video_library.home_payload(listing.get("videos", []), resumes, limit),
        "roots": cfg.get("roots", []),
        "folders": listing.get("folders", []),
        "total": len(listing.get("videos", [])),
        "truncated": bool(listing.get("truncated")),
        "resume": resumes,
        "list": _load_list_paths(),
    }


@router.get("/stream")
async def stream(path: str = Query(...)) -> FileResponse:
    """Range-capable video streaming (Starlette handles HTTP Range natively).

    Serves the raw file. Files the browser can't decode directly (AC3/EAC3/DTS
    audio, HEVC video, MKV containers) should be played via /transcode instead
    — see `info` which reports `needs_transcode`. Received shares are readable.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    ext = os.path.splitext(abs_path)[1].lower()
    media_type = {
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".webm": "video/webm",
        ".mkv": "video/x-matroska",
        ".mov": "video/quicktime",
        ".avi": "video/x-msvideo",
        ".flv": "video/x-flv",
        ".wmv": "video/x-ms-wmv",
        ".mpg": "video/mpeg",
        ".mpeg": "video/mpeg",
        ".ts": "video/mp2t",
        ".mts": "video/mp2t",
        ".3gp": "video/3gpp",
    }.get(ext, "application/octet-stream")
    return FileResponse(abs_path, media_type=media_type)


@router.get("/transcode")
async def transcode(
    path: str = Query(...),
    t: float = Query(default=0.0, ge=0),
    a: int = Query(default=0, ge=0),
    q: str | None = Query(default=None),
    acodec: str = Query(default="aac"),
):
    """Live processing for files the browser can't play directly.

    The server picks the lightest path that works (see `_playback_mode`):
    'remux' copies the video stream losslessly and only re-encodes audio to AAC
    when needed; 'transcode' re-encodes video (hardware VA-API/QuickSync when
    the service user can open a /dev/dri render node, libx264 otherwise) with downscaling per the quality preset.
    Output is a fragmented MP4 piped straight into the response — nothing is
    written to disk. `t` = start offset in seconds; `a` = audio track index;
    `q` = quality preset (fast|balanced|high), optional — without it the
    account's saved default applies (#161). The player re-requests with a new
    t when seeking past its buffer (a live pipe has no byte-range seek).

    All transcode command construction and streaming plumbing lives in
    services/video_transcode.py (#196); this endpoint only resolves the
    request (path scope, probe, playback mode/quality) and delegates.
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

    quality = _resolve_playback_quality(q)
    acodec = acodec if acodec in video_engine.AUDIO_CODECS else "aac"
    cfg_options = _load_config()["options"]
    return await video_transcode.stream(
        ffmpeg_bin=FFMPEG_BIN,
        abs_path=abs_path,
        info=info,
        start=start,
        mode=mode,
        track_idx=a,
        quality=quality,
        audio_bitrate=cfg_options["audio_bitrate"],
        acodec=acodec,
        engine=_ENGINE,
        hardware_decode_pref=bool(cfg_options.get("hardware_decode", True)),
    )


class HlsRequest(BaseModel):
    path: str
    t: float = 0.0
    a: int = 0
    q: str | None = None  # omitted = the account's saved playback preset (#161)
    # aac (default) | opus (browsers without AAC) | none (video only)
    acodec: str = "aac"


@router.post("/hls")
async def start_hls(payload: HlsRequest) -> dict:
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
    # 4K HDR z tonemapowaniem nie ma szans na żywo na tym CPU: mierzone
    # 0,16x realtime (1080p: 0,43x) — wąskim gardłem jest zscale, nie encoder.
    # Zamiast puszczać sesję, która nigdy nie nadąży (player buforuje w kółko),
    # mówimy wprost, że plik trzeba przygotować offline (render w tle).
    refusal = video_engine.live_transcode_refusal(info, mode, HDR_LIVE_MAX_HEIGHT)
    if refusal:
        raise HTTPException(status_code=409, detail=refusal)
    duration = float(info.get("duration") or 0)
    start = max(0.0, float(payload.t))
    if duration and start >= duration - 1:
        start = max(0.0, duration - 2)
    quality = _resolve_playback_quality(payload.q)
    acodec = payload.acodec if payload.acodec in video_engine.AUDIO_CODECS else "aac"
    cfg_options = _load_config()["options"]
    audio_bitrate = cfg_options["audio_bitrate"]
    engine_status = await _ENGINE.status()
    encoder = engine_status.get("encoder") if mode == "transcode" else None
    decode_hw = False
    if mode == "transcode" and encoder and cfg_options.get("hardware_decode", True):
        decode_hw, _reason = await _ENGINE.can_decode_hw(
            abs_path,
            info,
            encoder,
            engine_status.get("device"),
        )

    # Po sprawdzeniu `if not FFMPEG_BIN` powyżej typ jest już zawężony, ale
    # domknięcie traci to zawężenie — bierzemy lokalną kopię.
    ffmpeg_bin = FFMPEG_BIN

    def _factory(out_dir: str, use_encoder: str | None = encoder, use_decode_hw: bool = decode_hw) -> list[str]:
        return video_engine.build_hls_cmd(
            ffmpeg_bin,
            abs_path,
            info,
            start,
            use_encoder,
            mode,
            payload.a,
            quality,
            audio_bitrate,
            out_dir,
            decode_hw=use_decode_hw,
            device=engine_status.get("device"),
            loglevel=settings.FFMPEG_LOGLEVEL,
            acodec=acodec,
        )

    try:
        session = await _HLS.start(
            user_data.current_username(),
            abs_path,
            _factory,
            mode=mode,
            encoder=encoder,
            decode_hw=decode_hw,
        )
    except video_hls.HlsLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "5"}) from exc
    except video_hls.HlsStartError as exc:
        # A hardware probe can pass globally while a specific file fails (e.g.
        # 10-bit HEVC on h264_vaapi). Retry once with software so the browser
        # gets a stream instead of a dead player.
        msg = str(exc).lower()
        hw_failure = encoder in ("vaapi", "qsv") and any(
            marker in msg
            for marker in (
                "no usable encoding profile",
                "error while opening encoder",
                "function not implemented",
                "hwupload",
                "device creation failed",
            )
        )
        if hw_failure:
            logger.warning(
                "Hardware encode failed | owner=%s encoder=%s input=%s — retrying with libx264: %s",
                user_data.current_username(),
                encoder,
                abs_path,
                exc,
            )
            encoder = "libx264"
            decode_hw = False
            try:
                session = await _HLS.start(
                    user_data.current_username(),
                    abs_path,
                    lambda out_dir: _factory(out_dir, "libx264", False),
                    mode=mode,
                    encoder="libx264",
                    decode_hw=False,
                )
            except video_hls.HlsLimitError as retry_exc:
                raise HTTPException(status_code=429, detail=str(retry_exc), headers={"Retry-After": "5"}) from retry_exc
            except video_hls.HlsStartError as retry_exc:
                logger.error(
                    "HLS software fallback failed | owner=%s input=%s: %s",
                    user_data.current_username(),
                    abs_path,
                    retry_exc,
                )
                raise HTTPException(status_code=502, detail=str(retry_exc)) from retry_exc
        else:
            logger.error(
                "HLS start failed | owner=%s mode=%s encoder=%s decode=%s input=%s: %s",
                user_data.current_username(),
                mode,
                encoder or "none",
                "hw" if decode_hw else "sw",
                abs_path,
                exc,
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "session": session.sid,
        "playlist": f"/api/videos/hls/{session.sid}/index.m3u8",
        "duration": duration,
        "mode": mode,
        "encoder": encoder,
        "decode": "hw" if decode_hw else "sw",
        "acodec": acodec,
        "audio_tracks": info.get("audio_tracks", []),
    }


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


# ── Offline downloads: finite MP4 render ────────────────────────────────────


class RenderRequest(BaseModel):
    path: str
    q: str | None = None  # fast | balanced | original; omitted = the account default
    a: int = 0
    # The phone declares HEVC support (iPhone/Safari): "original" may then copy
    # the stream instead of re-encoding it for hours on the CPU.
    hevc: bool = False


class DownloadSettings(BaseModel):
    quality: str


EXPORT_QUALITY_CHOICES = (
    {"value": "auto", "label": "Auto · fastest", "bps": 0},
    {"value": "original", "label": "Original · no re-encode", "bps": 0},
    {"value": "balanced", "label": "1080p", "bps": 5_000_000},
    {"value": "fast", "label": "720p · small", "bps": 2_800_000},
    {"value": "tiny", "label": "480p · tiny", "bps": 1_500_000},
)


def _quality_bps() -> dict:
    """Video bitrate cap per download version, in bits per second.

    Both clients (the PWA and the Android app) size their pre-download estimate
    from these numbers instead of keeping their own copy of the constants. A
    copy (`auto`/`original`) is absent on purpose: its size is the source size.
    """
    return {
        choice["value"]: video_engine.output_bitrate_bps(choice["value"])
        for choice in EXPORT_QUALITY_CHOICES
        if choice["value"] not in ("auto", "original")
    }


@router.get("/download-settings")
async def get_download_settings() -> dict:
    """Default offline-download version for this account (shared by both UIs)."""
    options = _load_config()["options"]
    return {
        "quality": options.get("download_quality", "auto"),
        "qualities": list(EXPORT_QUALITY_CHOICES),
        "bps": _quality_bps(),
    }


@router.post("/download-settings")
async def set_download_settings(payload: DownloadSettings) -> dict:
    quality = (payload.quality or "").strip().lower()
    if quality not in EXPORT_QUALITIES:
        raise HTTPException(status_code=400, detail="Unknown download quality")

    def _apply(data):
        if not isinstance(data, dict):
            data = {}
        options = {**(data.get("options") or {}), "download_quality": quality}
        data["options"] = _sanitize_options(options)
        # An explicit choice marks the config as migrated: the download default
        # is never moved again after this point.
        data["schema"] = CONFIG_SCHEMA
        return data["options"]

    options = _config_store().update(_apply)
    logger.info(
        "Download settings saved | quality=%s user=%s", options["download_quality"], user_data.current_username()
    )
    return {"quality": options["download_quality"], "qualities": list(EXPORT_QUALITY_CHOICES), "bps": _quality_bps()}


@router.post("/exports", status_code=202)
async def create_export(payload: RenderRequest) -> dict:
    """Queue a compact MP4 (H.264 + AAC) for offline playback on a phone.

    ``q`` defaults to the account's ``download_quality`` (now ``auto``: copy the
    stream when the phone can play it, otherwise a small fast encode). "original"
    copies the existing H.264 stream (passthrough/remux — seconds) and falls back
    to a 1080p encode for HEVC/10-bit sources. Many jobs may be queued: they
    render one at a time and are reaped after the device stored them.
    """
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not FFMPEG_BIN:
        raise HTTPException(status_code=503, detail="ffmpeg not available")

    info = await video_library.probe(abs_path)
    cfg_options = _load_config()["options"]
    requested = (payload.q or cfg_options.get("download_quality") or "auto").strip().lower()
    if requested not in EXPORT_QUALITIES:
        requested = "auto"
    # "auto" collapses to a concrete preset before anything is queued, so the
    # job (and its size estimate) is honest about what will be produced.
    quality = video_engine.resolve_quality(info, requested, allow_hevc=payload.hevc)
    mode, note = video_engine.download_mode(info, quality, os.path.splitext(abs_path)[1], payload.a, payload.hevc)
    # An explicit "Original" on a source that cannot be copied is honestly
    # reported as a 1080p encode ("auto" never lands here: it picks 480/720p).
    if requested == "original" and mode == "transcode":
        quality = "balanced"
    audio_bitrate = cfg_options["audio_bitrate"]
    engine_status = await _ENGINE.status()
    encoder = engine_status.get("encoder")
    decode_hw = False
    if mode == "transcode" and encoder and cfg_options.get("hardware_decode", True):
        decode_hw, _reason = await _ENGINE.can_decode_hw(
            abs_path,
            info,
            encoder,
            engine_status.get("device"),
        )

    ffmpeg_bin = FFMPEG_BIN  # narrowed by the guard above; closures lose narrowing

    def _factory(out_path: str) -> list[str]:
        if mode == "passthrough":
            return []  # the original file is served as is — ffmpeg never runs
        return video_engine.build_render_cmd(
            ffmpeg_bin,
            abs_path,
            info,
            encoder,
            payload.a,
            quality,
            audio_bitrate,
            out_path,
            decode_hw=decode_hw,
            device=engine_status.get("device"),
            loglevel=settings.FFMPEG_LOGLEVEL,
            mode=mode,
        )

    try:
        st = os.stat(abs_path)
        source_key = (
            f"{abs_path}|{st.st_size}|{int(st.st_mtime)}|{quality}|{payload.a}|{mode}|{1 if payload.hevc else 0}"
        )
        job = await _RENDER.start(
            owner=user_data.current_username(),
            abs_path=abs_path,
            info=info,
            quality=quality,
            audio_idx=payload.a,
            source_key=source_key,
            cmd_factory=_factory,
            mode=mode,
            note=note,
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
    options = _load_config()["options"]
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
    owner = user_data.current_username()
    try:
        job = _RENDER.consume(job_id, owner)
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
        str(path),
        media_type="video/mp4",
        filename=f"{stem} ({label}).mp4",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/subtitles")
async def subtitles(path: str = Query(...)) -> dict:
    """Sibling subtitle files (.srt/.vtt) next to the video."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    folder = os.path.dirname(abs_path)
    stem = os.path.splitext(os.path.basename(abs_path))[0]

    def _find_subs() -> list[dict]:
        out: list[dict] = []
        try:
            for entry in sorted(os.scandir(folder), key=lambda e: e.name.lower()):
                if not entry.is_file(follow_symlinks=True):
                    continue
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in SUBTITLE_EXTS and not entry.name.startswith("."):
                    out.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            # Preferred match: same stem as the video.
                            "preferred": os.path.splitext(entry.name)[0] == stem,
                        }
                    )
        except OSError:
            pass  # intentional: a failure here must not break the caller
        return out

    return {"subtitles": await asyncio.to_thread(_find_subs)}


class SubtitleFetchRequest(BaseModel):
    """One provider result to download for a video (issue #160)."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=4096)
    id: str = Field(min_length=1, max_length=64)


@router.get("/subtitles/search")
async def subtitles_search(path: str = Query(...)) -> dict:
    """Search OpenSubtitles for a video without a sibling subtitle file.

    503 when no API key is configured (`ETHOS_SUBTITLE_API_KEY`); the key is
    never returned or logged.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        results = await asyncio.to_thread(subtitle_service.search, abs_path)
    except subtitle_service.SubtitleNotConfigured:
        raise HTTPException(
            status_code=503,
            detail="Subtitle provider is not configured — set ETHOS_SUBTITLE_API_KEY",
        ) from None
    except subtitle_service.SubtitleError as exc:
        logger.error("Subtitle search failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"results": results, "provider": subtitle_service.PROVIDER_NAME}


@router.post("/subtitles/fetch")
async def subtitles_fetch(payload: SubtitleFetchRequest) -> dict:
    """Download one searched subtitle, cache it under DATA_DIR and return VTT.

    The player renders the returned text directly and stores it with its
    existing offline subtitle cache (offline.js).
    """
    abs_path = _sanitize_read(payload.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        result = await asyncio.to_thread(subtitle_service.fetch, payload.id)
    except subtitle_service.SubtitleNotConfigured:
        raise HTTPException(
            status_code=503,
            detail="Subtitle provider is not configured — set ETHOS_SUBTITLE_API_KEY",
        ) from None
    except subtitle_service.SubtitleError as exc:
        logger.error("Subtitle fetch failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"ok": True, **result}


@router.get("/resume")
async def get_resume(path: str = Query(...)) -> dict:
    m = _load_resume_map()
    entry = m.get(_sanitize(path))
    if not entry:
        return {"resume": None}
    return {"resume": {k: entry[k] for k in ("time", "duration", "updated_at") if k in entry}}


@router.get("/resume/all")
async def get_resume_all() -> dict:
    """Whole resume map in one request (used to draw progress bars on cards)."""
    return {"resumes": _load_resume_map()}


@router.post("/resume")
async def set_resume(payload: ResumeRequest) -> dict:
    path = payload.path
    time_ = payload.time
    duration = payload.duration
    abs_path = _sanitize(path)

    async with _resume_lock:
        m = _load_resume_map()
        # Clear when the video is (nearly) finished or position is meaningless.
        if time_ < 5 or (duration and time_ >= duration * 0.97):
            m.pop(abs_path, None)
        else:
            m[abs_path] = {
                "time": round(time_, 2),
                "duration": round(duration, 2),
                "updated_at": __import__("time").time(),
            }
        _save_resume_map(m)
    return {"ok": True}


@router.delete("/resume")
async def clear_resume(path: str = Query(...)) -> dict:
    """Remove a title from Continue Watching without touching the file."""
    abs_path = _sanitize(path)

    def _drop(data):
        if isinstance(data, dict):
            data.pop(abs_path, None)
            return data
        return {}

    _resume_store().update(_drop)
    return {"ok": True}


class ListUpdate(BaseModel):
    path: str
    add: bool = True


@router.get("/list")
async def get_list() -> dict:
    """Per-user My List (server-side so web and Android agree)."""
    return {"paths": _load_list_paths()}


@router.post("/list")
async def set_list(payload: ListUpdate) -> dict:
    abs_path = _sanitize(payload.path)
    if payload.add and not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    def _mutate(data):
        paths = data.get("paths") if isinstance(data, dict) else []
        if not isinstance(paths, list):
            paths = []
        paths = [p for p in paths if isinstance(p, str) and p != abs_path]
        if payload.add:
            paths.insert(0, abs_path)
        data["paths"] = paths[:2000]
        return data

    _list_store().update(_mutate)
    return {"paths": _load_list_paths()}


@router.delete("/list")
async def delete_list(path: str = Query(...)) -> dict:
    abs_path = _sanitize(path)

    def _mutate(data):
        paths = data.get("paths") if isinstance(data, dict) else []
        if not isinstance(paths, list):
            paths = []
        data["paths"] = [p for p in paths if isinstance(p, str) and p != abs_path]
        return data

    _list_store().update(_mutate)
    return {"paths": _load_list_paths()}


@router.get("/thumbnail")
async def thumbnail(
    path: str = Query(...),
    w: int = Query(default=480, ge=160, le=1280),
    # t >= 0 → klatka z tego momentu (podgląd przy przewijaniu w aplikacji).
    # Cache kluczowany co 5 s, żeby przeciąganie nie tworzyło setek plików.
    t: float = Query(default=-1.0),
):
    """One-frame JPEG via ffmpeg, cached on disk keyed by path+mtime+size.

    Returns 404 when ffmpeg is missing or the grab fails — the UI falls back
    to a generic icon. The whole grab/cache pipeline lives in
    ``services/video_library.py`` (#195); this endpoint only sanitises the
    path and wraps the result in a FileResponse.
    """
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
    # Effective playback preset for clients that build transcode/HLS URLs
    # themselves (saved per-user default; balanced when unset/invalid — #161).
    result["quality"] = _resolve_playback_quality(None)
    st = _ENGINE.cached_status() or {}
    decode = st.get("decode") or {}
    result["engine"] = {
        "mode": mode,
        "encoder": st.get("encoder") if mode == "transcode" else None,
        "hw_decode_capable": bool(decode.get("vaapi") or decode.get("qsv")),
        "probed": bool(st),
    }
    return {"info": result}


# ── Metadata + local artwork (Phase 9) ───────────────────────────────────────
_metadata_refresh_guard = asyncio.Lock()  # one refresh run at a time
_metadata_auto_last: dict[str, float] = {}
_AUTO_FETCH_TTL = 6 * 3600
_AUTO_FETCH_MAX_GROUPS = 20


def _metadata_config(cfg: dict) -> dict:
    return cfg.get("tmdb") or {}


def _metadata_disabled(cfg: dict) -> str:
    provider = _metadata_config(cfg).get("provider") or metadata_service.DEFAULT_PROVIDER
    if provider == "off":
        return "Metadata is disabled — choose a source in Settings → Metadata"
    if provider == "tmdb" and not _metadata_config(cfg).get("api_key"):
        return "TMDB API key is not configured — add it or choose a keyless source"
    return ""


async def _auto_metadata_fetch(groups: list, config: dict) -> None:
    """Background metadata refresh; never blocks or fails the bootstrap call."""
    await asyncio.sleep(2.0)
    if _metadata_refresh_guard.locked():
        return
    async with _metadata_refresh_guard:
        try:
            stats = await asyncio.to_thread(
                metadata_service.refresh,
                groups,
                config,
                max_groups=_AUTO_FETCH_MAX_GROUPS,
            )
            logger.info("Metadata auto-fetch finished: %s", stats)
        except Exception as exc:  # background work must never crash the app
            logger.warning("Metadata auto-fetch failed: %s", exc)


def _schedule_auto_metadata(username: str, cfg: dict, videos: list[dict]) -> None:
    """One bounded auto-fetch per user per 6 h, only for missing titles."""
    meta_cfg = _metadata_config(cfg)
    if not meta_cfg.get("auto_fetch"):
        return
    provider = meta_cfg.get("provider") or metadata_service.DEFAULT_PROVIDER
    if provider == "off" or (provider == "tmdb" and not meta_cfg.get("api_key")):
        return
    now = time.monotonic()
    last = _metadata_auto_last.get(username, 0.0)
    if now - last < _AUTO_FETCH_TTL:
        return
    matches = metadata_service.load_matches()
    groups = metadata_service.build_groups(
        videos,
        matches,
        max_groups=_AUTO_FETCH_MAX_GROUPS,
        only_missing=True,
    )
    if not groups or _metadata_refresh_guard.locked():
        return
    _metadata_auto_last[username] = now
    task_registry.spawn(
        _auto_metadata_fetch(groups, dict(meta_cfg)),
        name=f"metadata-auto:{username}",
    )


@router.get("/tmdb/status")
@router.get("/metadata/status")
async def metadata_status() -> dict:
    """Metadata provider/key state + match counts (raw key never returned)."""
    cfg = _load_config()
    return metadata_service.status(_metadata_config(cfg))


@router.get("/metadata/test")
async def metadata_test() -> dict:
    """Check every configured source; keyless works without any API key."""
    cfg = _load_config()
    return await asyncio.to_thread(
        metadata_service.test_providers,
        _metadata_config(cfg),
    )


@router.get("/tmdb/test")
async def tmdb_test_legacy() -> dict:
    """Legacy TMDB-only test used by package 2.0.x (keeps its 400 semantics)."""
    cfg = _load_config()
    key = _metadata_config(cfg).get("api_key", "")
    if not key:
        raise HTTPException(
            status_code=400,
            detail="TMDB API key not configured — use a keyless source or add a key",
        )
    result = await asyncio.to_thread(
        metadata_service.test_providers,
        {**_metadata_config(cfg), "provider": "tmdb"},
    )
    return result


@router.post("/tmdb/refresh")
@router.post("/metadata/refresh")
async def metadata_refresh(payload: MetadataRefreshRequest | None = Body(default=None)) -> dict:
    """Fetch metadata for the library (batch) or one file (`path`).

    Uses the configured provider chain: TMDB when a key is present, otherwise
    Cinemeta and TVmaze. `force` re-queries cached entries (a provider switch or
    "Re-fetch all"); without it fresh entries are skipped. Artwork is cached
    locally; files are never renamed or moved.
    """
    cfg = _load_config()
    meta_cfg = _metadata_config(cfg)
    disabled = _metadata_disabled(cfg)
    if disabled:
        raise HTTPException(status_code=400, detail=disabled)
    single = payload.path if payload else None
    force = bool(payload.force) if payload else False

    async with _metadata_refresh_guard:
        try:
            if single:
                abs_path = _sanitize(single)
                result = await asyncio.to_thread(
                    metadata_service.refresh_single,
                    abs_path,
                    meta_cfg,
                    force=force,
                )
            else:
                listing = await asyncio.to_thread(video_library.walk_all, cfg["roots"], "")
                groups = metadata_service.build_groups(
                    listing.get("videos", []),
                    only_missing=not force,
                )
                result = await asyncio.to_thread(
                    metadata_service.refresh,
                    groups,
                    meta_cfg,
                    force=force,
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
        str(path),
        media_type=metadata_service.image_media_type(path),
        headers={"Cache-Control": "max-age=604800"},
    )
