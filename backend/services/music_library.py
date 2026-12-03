"""EthOS NAS — the on-disk music library (music dir, listing, sidecar metadata).

Extracted from ``routers/music.py`` (TODO.md P2-04) so the search layer, the
download worker and the router share one implementation. Pure filesystem work:
no router imports, no heavy dependencies.

Each track is ``<stem>.m4a`` plus a ``<stem>.m4a.meta.json`` sidecar with the
source metadata; audio without a sidecar is still listed (and playable).
"""

import json
import logging
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.services import user_data

logger = logging.getLogger("ethos-nas.services.music_library")

# Extensions the library treats as audio (downloads + orphan listing).
AUDIO_EXTS = (".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac")

DEFAULT_CONFIG: Dict[str, Any] = {
    # Where downloaded tracks are stored (NAS-side library)
    "download_dir": str(Path.home() / "Music" / "Ethos"),
}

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
