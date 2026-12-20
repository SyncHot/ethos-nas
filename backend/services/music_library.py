"""EthOS NAS — the on-disk music library (music dir, listing, sidecar metadata).

Extracted from ``routers/music.py`` (TODO.md P2-04) so the search layer, the
download worker and the router share one implementation. Pure filesystem work:
no router imports, no heavy dependencies.

Each track is ``<stem>.m4a`` plus a ``<stem>.m4a.meta.json`` sidecar with the
source metadata; audio without a sidecar is still listed (and playable).
The per-account settings document (download dir, device sync marker) and the
library view/file endpoints live here too — P2-04 moved them out of the router.
"""

import asyncio
import json
import logging
import os
import shutil
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.services import user_data
from backend.services.music_catalogs import proxy_artwork

logger = logging.getLogger("ethos-nas.services.music_library")

# Extensions the library treats as audio (downloads + orphan listing).
AUDIO_EXTS = (".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac")

DEFAULT_CONFIG: Dict[str, Any] = {
    # Where downloaded tracks are stored (NAS-side library)
    "download_dir": str(Path.home() / "Music" / "Ethos"),
}


# ── Settings models (P2-04: moved next to the config code that uses them) ────


class MusicConfigRequest(BaseModel):
    """Only the library download directory is user-configurable."""

    model_config = {"extra": "forbid"}
    download_dir: str = Field(default="", max_length=4096)


class MusicConfigResponse(BaseModel):
    download_dir: str
    ffmpeg_available: bool
    ytdlp_version: Optional[str] = None
    # How many tracks the account had on a device the last time a client synced —
    # lets a wiped phone say "there were 120 here" instead of downloading silently.
    device_count: int = 0
    device_at: int = 0


class MusicDeviceStateRequest(BaseModel):
    """`{"count": N}` — how many downloads the calling device currently holds."""

    model_config = {"extra": "forbid"}
    count: int = Field(default=0, ge=0, le=100_000)


# Library listing is reused by /library, /search and /search/suggest; a short
# cache keeps per-keystroke suggestions from scanning the directory each time.
LIBRARY_CACHE_TTL = 20.0
_library_cache: Optional[Tuple[float, List[dict]]] = None


def config_store():
    """Per-user music settings (each account has its own download dir)."""
    return user_data.user_store("music_config.json")


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    data = config_store().load()
    if isinstance(data, dict):
        cfg.update(data)
    return cfg


def save_config(cfg: dict) -> None:
    config_store().save(cfg)


def music_dir() -> Path:
    """The per-user folder downloads land in (created on demand).

    A hand-edited or legacy config could point inside DATA_DIR, where package
    data removal would wipe the library; that path is ignored and the default
    is used instead (with a warning), so files never live next to app state.
    """
    from backend.config import settings

    configured = Path(load_config()["download_dir"]).expanduser()
    data_dir = Path(os.path.realpath(str(settings.DATA_DIR)))
    real = Path(os.path.realpath(str(configured)))
    if real == data_dir or str(real).startswith(str(data_dir) + os.sep):
        logger.warning(
            "music: download_dir %s lives inside the EthOS state directory — using the default library",
            configured,
        )
        configured = Path(DEFAULT_CONFIG["download_dir"]).expanduser()
    configured.mkdir(parents=True, exist_ok=True)
    return configured


def file_info(meta_file: Path) -> dict:
    """Build a library entry from a sidecar meta file (or bare audio file).

    ``url`` is token-less on purpose — clients append their own `&token=`.
    """
    try:
        meta = json.loads(meta_file.read_text())
    except (json.JSONDecodeError, OSError):
        meta = {}
    name = meta_file.name[: -len(".meta.json")] if meta_file.name.endswith(".meta.json") else meta_file.name
    audio = meta_file.with_name(name) if meta_file.name.endswith(".meta.json") else meta_file
    return {
        "name": audio.name,
        "title": meta.get("title", Path(audio.stem).name),
        "artist": meta.get("artist", ""),
        "thumbnail": meta.get("thumbnail", ""),
        "duration": int(meta.get("duration") or 0),
        "video_id": meta.get("video_id", ""),
        "size": int(audio.stat().st_size) if audio.is_file() else 0,
        "modified": audio.stat().st_mtime if audio.is_file() else 0,
        "url": f"/api/music/library-file?name={urllib.parse.quote(audio.name)}",
    }


def library_items() -> List[dict]:
    """Downloaded tracks (metadata + orphan audio), newest first."""
    folder = music_dir()
    items: List[dict] = []
    for meta_file in sorted(folder.glob("*.meta.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            items.append(file_info(meta_file))
        except OSError:
            continue
    # Orphan audio files (no metadata) — still playable.
    seen = {item["name"] for item in items}
    for path in sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTS or path.name in seen:
            continue
        items.append(
            {
                "name": path.name,
                "title": path.stem.replace(" - ", " — "),
                "artist": "",
                "thumbnail": "",
                "duration": 0,
                "video_id": "",
                "size": int(path.stat().st_size),
                "modified": path.stat().st_mtime,
                "url": f"/api/music/library-file?name={urllib.parse.quote(path.name)}",
            }
        )
    return items


def library_items_cached() -> List[dict]:
    """``library_items()`` behind a short TTL (suggestions hit this per keystroke)."""
    global _library_cache
    now = time.monotonic()
    if _library_cache and now - _library_cache[0] < LIBRARY_CACHE_TTL:
        return _library_cache[1]
    items = library_items()
    _library_cache = (now, items)
    return items


def invalidate_cache() -> None:
    """Drop the listing cache (after a download or a delete)."""
    global _library_cache
    _library_cache = None


def clean_stem(title: str, artist: str) -> str:
    """'Artist — Title' filename without duplicating the artist in the title."""
    import re

    text = re.sub(r'[\\/:*?"<>|]+', " ", title or "").strip()
    who = re.sub(r'[\\/:*?"<>|]+', " ", artist or "").strip()
    if who and text:
        index = text.lower().find(who.lower())
        if index >= 0:
            stripped = (text[:index] + text[index + len(who) :]).strip(" -–—|·")
            if stripped:
                text = stripped
    stem = f"{who} - {text}" if who else text
    return re.sub(r"\s{2,}", " ", stem).strip()[:150]


# ── Settings operations (thin router endpoints delegate here) ─────────


def config_view() -> dict:
    """Music app settings (download dir + engine/ffmpeg availability)."""
    from backend.services import ytdlp_service  # lazy: ytdlp_service imports this module

    cfg = load_config()
    return {
        "download_dir": str(Path(cfg["download_dir"]).expanduser()),
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "ytdlp_version": ytdlp_service.version(),
        "device_count": int(cfg.get("device_count") or 0),
        "device_at": int(cfg.get("device_at") or 0),
    }


def set_device_state(count: int) -> dict:
    """Remember how many downloads the calling device holds.

    Written by the PWA after it syncs. A device whose storage was cleared can then
    say "last time this account had N tracks here" instead of re-downloading
    everything without asking.
    """
    cfg = load_config()
    cfg["device_count"] = int(count)
    cfg["device_at"] = int(time.time())
    save_config(cfg)
    return {"count": cfg["device_count"], "at": cfg["device_at"]}


def set_download_dir(new_dir_raw: str) -> dict:
    """Update music settings (only download_dir is user-configurable)."""
    from backend.config import settings
    from backend.services import path_scope

    cfg = load_config()
    new_dir = (new_dir_raw or "").strip()
    if new_dir:
        # Absolute-path requirement, symlink resolution and the caller's scope
        # all live in path_scope.sanitize(); a non-admin cannot point the
        # library outside their home or the shared mounts.
        safe = path_scope.sanitize(new_dir)
        # data_dir is never user-facing, and an admin *could* point it at
        # packages/data/<id> — uninstalling that package (with data) would delete
        # the whole music library. Refuse it instead of losing files on an update.
        data_dir = os.path.realpath(str(settings.DATA_DIR))
        if os.path.realpath(safe) == data_dir or os.path.realpath(safe).startswith(data_dir + os.sep):
            raise HTTPException(
                status_code=422,
                detail="Katalog muzyki nie może leżeć w katalogu danych EthOS — zostałby usunięty razem z danymi aplikacji",
            )
        cfg["download_dir"] = safe
    save_config(cfg)
    return {"download_dir": str(Path(cfg["download_dir"]).expanduser())}


# ── Library view / file operations (thin router endpoints delegate here) ────


async def library_view(limit: int, offset: int) -> dict:
    """Downloaded tracks (audio + sidecar metadata), newest first, paginated."""
    items = await asyncio.to_thread(library_items)
    total = len(items)
    window = [
        {**t, "thumbnail": proxy_artwork(t.get("thumbnail"))}
        for t in (items[offset : offset + limit] if limit else items[offset:])
    ]
    return {"dir": str(music_dir()), "count": total, "total": total, "items": window, "limit": limit, "offset": offset}


def serve_library_file(name: str):
    """Serve a downloaded file (Range-capable) for local playback.

    Starlette's FileResponse streams from disk in chunks and handles HTTP
    Range requests natively — the previous hand-rolled version read whole
    files into memory on non-range requests (OOM risk on big tracks).
    """
    folder = music_dir()
    safe = Path(name).name  # strip any path components
    f = folder / safe
    if not f.is_file():
        raise HTTPException(status_code=404, detail="Plik nie istnieje")

    ctype = (
        "audio/mp4"
        if f.suffix.lower() == ".m4a"
        else ("audio/ogg" if f.suffix.lower() in (".opus", ".ogg") else "application/octet-stream")
    )
    return FileResponse(str(f), media_type=ctype)


def remove_library_file(name: str) -> dict:
    """Remove a downloaded file (+ its metadata sidecar)."""
    folder = music_dir()
    safe = Path(name).name
    f = folder / safe
    meta = f.with_name(f.name + ".meta.json")
    if not f.is_file():
        raise HTTPException(status_code=404, detail="Plik nie istnieje")
    f.unlink()
    if meta.is_file():
        meta.unlink()
    invalidate_cache()
    return {"deleted": safe}
