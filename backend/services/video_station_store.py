"""EthOS NAS — Videos app state stores (ethos-nas#197).

Per-user library config, playback resume positions and My List for the Videos
router, extracted from ``routers/video_station.py`` so the router keeps only
request handling. All three stores are per-user JSON files under the user's
data slice (``services/user_data.py``) — nothing is shared between accounts
and ``<DATA_DIR>`` is never exposed through them.

The public helpers mirror the old router-private functions one-for-one; the
router re-exports the historical underscore names for existing callers/tests.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import time

from fastapi import HTTPException

from backend.services import path_scope, user_data, video_engine
from backend.services.metadata import service as metadata_service

logger = logging.getLogger("ethos-nas.services.video_station_store")


def config_store():
    """Per-user library config (roots/options/TMDB), never shared."""
    return user_data.user_store("video_station_config.json", version=1)


def resume_store():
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
        # Per-client transcode profiles (devices + hw encode detection)
        "client_profiles": {
            "phone": {"max_height": 720, "quality": "fast", "direct_play": False},
            "desktop": {"max_height": 0, "quality": "balanced", "direct_play": True},
            "tv": {"max_height": 1080, "quality": "balanced", "direct_play": False},
            "browser": {"max_height": 1080, "quality": "balanced", "direct_play": False},
        },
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

AUDIO_BITRATES = video_engine.AUDIO_BITRATES

EXPORT_QUALITIES = video_engine.EXPORT_QUALITIES


def sanitize_tmdb(tmdb_cfg, prev=None) -> dict:
    """Validate the metadata section; partial patches keep previous values."""
    return metadata_service.sanitize_config(tmdb_cfg, prev)


def mask_tmdb(tmdb_cfg: dict) -> dict:
    """Config-safe view of the metadata section (raw key never leaves the server)."""
    return metadata_service.mask_config(tmdb_cfg)


def sanitize_options(options: dict) -> dict:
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
            elif k == "client_profiles" and isinstance(v, dict):
                # Merge per-client profiles shallowly, validate structure
                merged = dict(base.get("client_profiles", {}))
                for name, prof in v.items():
                    if not isinstance(prof, dict):
                        continue
                    mh = prof.get("max_height")
                    q = prof.get("quality")
                    dp = prof.get("direct_play")
                    if mh is not None:
                        try:
                            mh = int(mh)
                            if mh < 0:
                                mh = 0
                        except Exception:
                            mh = None
                    if q and q in QUALITY_PRESETS:
                        q = q
                    else:
                        q = None
                    merged[name] = {
                        "max_height": mh if mh is not None else merged.get(name, {}).get("max_height", 0),
                        "quality": q if q else merged.get(name, {}).get("quality", "balanced"),
                        "direct_play": bool(dp) if dp is not None else merged.get(name, {}).get("direct_play", False),
                    }
                base[k] = merged
    return base


def is_allowed(abs_path: str) -> bool:
    """True when the caller's own path scope accepts `abs_path`."""
    try:
        path_scope.sanitize(abs_path)
        return True
    except HTTPException:
        return False


def is_allowed_read(abs_path: str) -> bool:
    """Own scope or a received share — for read-only browsing endpoints."""
    try:
        path_scope.sanitize_read(abs_path)
        return True
    except HTTPException:
        return False


def load_config() -> dict:
    data = config_store().load()
    if not isinstance(data, dict) or not data:
        return copy.deepcopy(DEFAULT_CONFIG)
    roots = [r for r in (data.get("roots") or []) if isinstance(r, str) and is_allowed(r)]
    cfg = {
        "roots": roots,
        "options": sanitize_options(data.get("options") or {}),
        "tmdb": sanitize_tmdb(data.get("tmdb")),
    }
    # One-time: the old shipped download default was 480p. "auto" is strictly
    # faster (a copy when the phone can play the file), so the default moves
    # once; an explicit choice made after this migration is never touched.
    if int(data.get("schema") or 1) < CONFIG_SCHEMA:
        if cfg["options"].get("download_quality") == "tiny":
            cfg["options"]["download_quality"] = "auto"
        save_config(cfg)
    return cfg


def save_config(config: dict) -> None:
    config_store().save({**config, "schema": CONFIG_SCHEMA})


def config_view() -> dict:
    """GET /config payload: saved config + auto-seeded home + allowed roots.

    Auto-seeds the current user's home on first run so the app is not empty.
    """
    cfg = load_config()
    username, role = path_scope.current_identity()
    if not cfg["roots"]:
        home = path_scope.home_dir(username)
        if home and is_allowed(home):
            cfg["roots"] = [home]
    return {
        **cfg,
        "allowed_roots": list(path_scope.allowed_roots(username, role)),
        "tmdb": mask_tmdb(cfg.get("tmdb") or {}),
    }


def save_config_payload(roots_in, options_in, tmdb_in) -> dict:
    """POST /config payload handling: sanitise roots/options/tmdb and save."""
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
    prev = load_config()
    # Partial patches keep the other settings: a client that only changes `sort`
    # must not silently reset the download version or hardware decode.
    merged_options = {**(prev.get("options") or {}), **(options_in or {})}
    cfg = {
        "roots": roots,
        "options": sanitize_options(merged_options),
        "tmdb": sanitize_tmdb(tmdb_in, prev.get("tmdb")),
    }
    save_config(cfg)
    return {**cfg, "tmdb": mask_tmdb(cfg["tmdb"])}


def resolve_playback_quality(q: str | None) -> str:
    """Effective transcode preset for a request (#161).

    Resolution order: an explicit valid `q` wins; otherwise the account's
    saved default (``options.quality``, persisted per user via /config);
    anything invalid or missing falls back to ``balanced``. `load_config`
    already whitelist-sanitises the stored value, so a corrupt store can
    never leak an unknown preset into ffmpeg arguments.
    """
    if q in QUALITY_PRESETS:
        return q
    try:
        saved = str((load_config()["options"].get("quality") or "")).strip().lower()
    except Exception:  # noqa: BLE001 — a broken store must not block playback
        logger.error("Could not read saved video quality preset; using balanced", exc_info=True)
        return "balanced"
    return saved if saved in QUALITY_PRESETS else "balanced"


# ── Resume positions ──────────────────────────────────────────────────────────

_resume_lock = asyncio.Lock()


def load_resume_map() -> dict:
    data = resume_store().load()
    return data if isinstance(data, dict) else {}


def save_resume_map(m: dict) -> None:
    resume_store().save(m)


async def set_resume_position(abs_path: str, time_: float, duration: float) -> None:
    """Save (or clear, when finished/nearly finished) one playback position."""
    async with _resume_lock:
        m = load_resume_map()
        # Clear when the video is (nearly) finished or position is meaningless.
        if time_ < 5 or (duration and time_ >= duration * 0.97):
            m.pop(abs_path, None)
        else:
            m[abs_path] = {
                "time": round(time_, 2),
                "duration": round(duration, 2),
                "updated_at": time.time(),
            }
        save_resume_map(m)


def clear_resume_position(abs_path: str) -> None:
    """Remove a title from Continue Watching without touching the file."""

    def _drop(data):
        if isinstance(data, dict):
            data.pop(abs_path, None)
            return data
        return {}

    resume_store().update(_drop)


# ── My List ───────────────────────────────────────────────────────────────────


def list_store():
    """Per-user My List (server-side so web and Android agree)."""
    return user_data.user_store("video_station_list.json")


def load_list_paths() -> list[str]:
    data = list_store().load()
    paths = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths, list):
        return []
    return [p for p in paths if isinstance(p, str)][:2000]


def add_list_path(abs_path: str) -> list[str]:
    """Add a path to the front of My List (idempotent); returns the new list."""

    def _mutate(data):
        paths = data.get("paths") if isinstance(data, dict) else []
        if not isinstance(paths, list):
            paths = []
        paths = [p for p in paths if isinstance(p, str) and p != abs_path]
        paths.insert(0, abs_path)
        data["paths"] = paths[:2000]
        return data

    list_store().update(_mutate)
    return load_list_paths()


def remove_list_path(abs_path: str) -> list[str]:
    """Remove a path from My List; returns the new list."""

    def _mutate(data):
        paths = data.get("paths") if isinstance(data, dict) else []
        if not isinstance(paths, list):
            paths = []
        data["paths"] = [p for p in paths if isinstance(p, str) and p != abs_path]
        return data

    list_store().update(_mutate)
    return load_list_paths()


def set_download_quality(quality: str) -> str:
    """Persist the default offline-download version; marks the schema migrated.

    An explicit choice marks the config as migrated: the download default is
    never moved again after this point. Returns the saved quality.
    """

    def _apply(data):
        if not isinstance(data, dict):
            data = {}
        options = {**(data.get("options") or {}), "download_quality": quality}
        data["options"] = sanitize_options(options)
        data["schema"] = CONFIG_SCHEMA
        return data["options"]

    options = config_store().update(_apply)
    logger.info(
        "Download settings saved | quality=%s user=%s", options["download_quality"], user_data.current_username()
    )
    return options["download_quality"]
