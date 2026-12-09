"""EthOS NAS — talks to the Music engine package (yt-dlp) and caches its results.

Extracted from ``routers/music.py`` (TODO.md P2-04). The engine lives in the
``ethos-music-engine`` package with its own venv; this module is the only place
that speaks to it over loopback. Every call is blocking, so callers must wrap it
in ``asyncio.to_thread``.

Nothing here imports a router (``scripts/check_boundaries.py``).
"""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException

from backend.services import music_library, music_search, package_client

logger = logging.getLogger("ethos-nas.services.ytdlp_service")

MUSIC_ENGINE = "ethos-music-engine"
ENGINE_MISSING = 'Silnik muzyczny nie jest zainstalowany — zainstaluj pakiet "Music Engine" w Packages.'

# Resolved stream URLs expire on YouTube's side; keep them short-lived.
STREAM_CACHE_TTL_SEC = 30 * 60
STREAM_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"
stream_cache: Dict[str, Tuple[str, str, float]] = {}  # video_id -> (url, content_type, expires_at)

# yt-dlp costs seconds per call, so identical queries are cached briefly and
# concurrent identical queries share a single call (single-flight per key).
SEARCH_CACHE_TTL = 600.0  # seconds
SEARCH_CACHE_MAX = 200  # distinct (query, fetch) pairs
STREAM_CACHE_MAX = 256  # resolved stream URLs kept at most
_search_cache: "OrderedDict[Tuple[str, int], Tuple[float, List[dict]]]" = OrderedDict()
_search_locks: Dict[Tuple[str, int], asyncio.Lock] = {}


def engine_failure(exc: Exception) -> HTTPException:
    """Map a package-client failure to the HTTP error the app expects."""
    if isinstance(exc, package_client.PackageUnavailable):
        return HTTPException(status_code=503, detail=ENGINE_MISSING)
    return HTTPException(status_code=502, detail=f"Silnik muzyczny: {exc}")


def search(query: str, limit: int) -> List[dict]:
    """Flat search — delegated to the Music engine package (already flat)."""
    try:
        payload = package_client.post_json(
            MUSIC_ENGINE,
            "/search",
            {"query": query, "limit": limit},
            timeout=60,
        )
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        raise engine_failure(exc) from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


async def search_cached(query: str, fetch: int) -> Tuple[List[dict], bool]:
    """yt-dlp results for ``query`` (cached). Returns ``(items, was_cached)``."""
    fetch = max(1, min(int(fetch), 100))
    key = (music_search.fold(query), fetch)
    now = time.monotonic()

    hit = _search_cache.get(key)
    if hit and now - hit[0] < SEARCH_CACHE_TTL:
        _search_cache.move_to_end(key)
        return [dict(item) for item in hit[1]], True

    lock = _search_locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _search_cache.get(key)
        if hit and time.monotonic() - hit[0] < SEARCH_CACHE_TTL:
            return [dict(item) for item in hit[1]], True
        items = await asyncio.to_thread(search, query, fetch)
        _search_cache[key] = (time.monotonic(), items)
        _search_cache.move_to_end(key)
        while len(_search_cache) > SEARCH_CACHE_MAX:
            _search_cache.popitem(last=False)
        _search_locks.pop(key, None)
        return [dict(item) for item in items], False


def resolve(video_id: str, fmt: Optional[str] = None) -> dict:
    """Resolve one video → metadata + direct (IP-bound) stream URL (engine package)."""
    try:
        info = package_client.post_json(
            MUSIC_ENGINE,
            "/resolve",
            {"video_id": video_id, "fmt": fmt or ""},
            timeout=60,
        )
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        raise engine_failure(exc) from exc
    if not isinstance(info, dict):
        raise HTTPException(status_code=502, detail="Silnik muzyczny zwrócił niepoprawne dane")
    return {
        "id": info.get("id") or video_id,
        "title": (info.get("title") or "").strip(),
        "artist": (info.get("artist") or "").strip(),
        "duration": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        "url": info.get("url") or "",
        "ext": info.get("ext") or "",
    }


def resolve_stream(video_id: str) -> Tuple[str, str]:
    """Cached stream URL + content type for the proxy endpoint."""
    now = time.time()
    hit = stream_cache.get(video_id)
    if hit and hit[2] > now:
        return hit[0], hit[1]

    info = resolve(video_id, fmt=STREAM_FORMAT)
    url = info["url"]
    if not url:
        raise HTTPException(status_code=502, detail="YouTube nie zwróciła strumienia dla tego utworu")

    ctype = f"audio/{'mp4' if info['ext'] in ('m4a', 'aac', 'mp4') else 'webm'}"
    stream_cache[video_id] = (url, ctype, now + STREAM_CACHE_TTL_SEC)
    if len(stream_cache) > STREAM_CACHE_MAX:
        for stale in [key for key, value in stream_cache.items() if value[2] <= now]:
            stream_cache.pop(stale, None)
        # Every entry may still be fresh — hard-cap with the oldest inserts so
        # a long listening session cannot grow the cache without bound.
        while len(stream_cache) > STREAM_CACHE_MAX:
            stream_cache.pop(next(iter(stream_cache)), None)
    return url, ctype


def download(video_id: str) -> dict:
    """Download bestaudio → m4a into the music dir (engine package does the fetch)."""
    folder = music_library.music_dir()
    resolved = resolve(video_id)
    stem = music_library.clean_stem(resolved["title"], resolved["artist"]) or video_id

    # Skip duplicates (same source video already downloaded).
    for meta_file in folder.glob("*.meta.json"):
        try:
            meta = json.loads(meta_file.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if meta.get("video_id") == video_id and (folder / meta_file.name[: -len(".meta.json")]).is_file():
            return {"status": "exists", **music_library.file_info(meta_file)}

    try:
        payload = package_client.post_json(
            MUSIC_ENGINE,
            "/download",
            {"video_id": video_id, "dest_dir": str(folder), "stem": stem},
            timeout=900,
        )
    except (package_client.PackageUnavailable, package_client.PackageCallError) as exc:
        raise engine_failure(exc) from exc

    produced = Path(str((payload or {}).get("path") or ""))
    try:
        inside = folder.resolve() in produced.resolve().parents
    except OSError:
        inside = False
    if not inside or not produced.is_file():
        logger.error("Engine reported %r, which is not a file inside %s", produced, folder)
        raise HTTPException(status_code=502, detail="Pobieranie zakończone, ale nie znaleziono pliku")

    # Remove leftovers (e.g. the native .webm the engine may have left behind).
    prefix = stem + "."
    for leftover in folder.iterdir():
        if (
            leftover != produced
            and leftover.name.startswith(prefix)
            and leftover.suffix.lower() in music_library.AUDIO_EXTS
        ):
            try:
                leftover.unlink()
            except OSError:
                pass  # best-effort cleanup — nothing to report

    meta = {
        "video_id": video_id,
        "title": resolved["title"],
        "artist": resolved["artist"],
        "thumbnail": resolved["thumbnail"],
        "duration": resolved["duration"],
        "added_at": datetime.now(timezone.utc).isoformat(),
    }
    meta_file = produced.with_name(produced.name + ".meta.json")
    meta_file.write_text(json.dumps(meta, indent=2))
    music_library.invalidate_cache()
    return {"status": "downloaded", **music_library.file_info(meta_file)}


def version() -> Optional[str]:
    """yt-dlp version inside the engine package (None when it is not installed)."""
    try:
        info = package_client.get_json(MUSIC_ENGINE, "/health", timeout=5)
    except (package_client.PackageUnavailable, package_client.PackageCallError):
        return None
    found = info.get("version") if isinstance(info, dict) else None
    return str(found) if found else None
