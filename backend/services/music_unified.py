"""EthOS NAS — unified music search layer (cache, ranking, cross-source results).

Extracted from ``routers/music.py`` (TODO.md P2-04). yt-dlp costs seconds per
call, so identical queries are cached briefly and concurrent identical queries
share a single call (single-flight per key). Ranking itself
(``services/music_search.py``) is pure Python and cheap.

The module keeps the historical private names (``_search_cache``, ``_search_sync``,
…) because ``tests/test_music_search_service.py`` monkeypatches them — the tests
import this module directly, so the patch points live here now.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Dict, List, Tuple

from fastapi import HTTPException

from backend.services import music_search, ytdlp_service
from backend.services.music_catalogs import (
    load_podcast_catalog as _load_podcast_catalog,
)
from backend.services.music_catalogs import (
    load_radio_catalog as _load_radio_catalog,
)
from backend.services.music_catalogs import proxy_artwork as _proxy_artwork
from backend.services.music_library import library_items_cached as _library_items_cached
from backend.services.music_state_service import user_state as _user_state

logger = logging.getLogger("ethos-nas.services.music_unified")

SEARCH_CACHE_TTL = 600.0  # seconds
SEARCH_CACHE_MAX = 200  # distinct (query, fetch) pairs
_search_cache: "OrderedDict[Tuple[str, int], Tuple[float, List[dict]]]" = OrderedDict()
_search_locks: Dict[Tuple[str, int], asyncio.Lock] = {}

# The engine call — a module alias so tests can swap it (`router._search_sync = …`).
_search_sync = ytdlp_service.search


async def _search_cached(query: str, fetch: int) -> Tuple[List[dict], bool]:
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
        items = await asyncio.to_thread(_search_sync, query, fetch)
        _search_cache[key] = (time.monotonic(), items)
        _search_cache.move_to_end(key)
        while len(_search_cache) > SEARCH_CACHE_MAX:
            _search_cache.popitem(last=False)
        _search_locks.pop(key, None)
        return [dict(item) for item in items], False


async def _search_tracks(query: str, limit: int, offset: int) -> dict:
    """Ranked YouTube results window + pagination info."""
    fetch = min(100, max(offset + limit + 10, limit))
    variants = music_search.query_variants(query)
    raw, cached = await _search_cached(variants[0], fetch)
    ranked = music_search.rank_tracks(variants[0], raw)

    # Diacritics-free fallback: “zolw” can still match “Żółw” when YouTube's own
    # relevance for the literal query is poor.
    if len(ranked) < max(5, limit // 3) and len(variants) > 1:
        extra, extra_cached = await _search_cached(variants[1], fetch)
        cached = cached and extra_cached
        ranked = music_search.rank_tracks(variants[0], raw + extra)

    window = [{**t, "thumbnail": _proxy_artwork(t.get("thumbnail"))} for t in ranked[offset : offset + limit]]
    return {
        "items": window,
        "total": len(ranked),
        "has_more": offset + limit < len(ranked),
        "cached": cached,
    }


def _search_podcasts(query: str, limit: int) -> List[dict]:
    from backend.services.music_catalogs import PODCAST_FIELD_WEIGHTS

    catalog = _load_podcast_catalog()
    return music_search.search_catalog(
        catalog["podcasts"], query, name_keys=("name",), field_weights=PODCAST_FIELD_WEIGHTS, limit=limit
    )


def _search_radio(query: str, limit: int) -> List[dict]:
    from backend.services.music_catalogs import RADIO_FIELD_WEIGHTS

    catalog = _load_radio_catalog()
    return music_search.search_catalog(
        catalog["stations"], query, name_keys=("name",), field_weights=RADIO_FIELD_WEIGHTS, limit=limit
    )


def _search_library(query: str, limit: int) -> List[dict]:
    items = _library_items_cached()
    return music_search.search_catalog(
        items, query, name_keys=("title",), field_weights={"title": 20.0, "artist": 5.0}, limit=limit
    )


def _search_playlists(request, query: str, limit: int) -> List[dict]:
    """Playlist names + their track titles (top 20 tracks per playlist)."""
    _, state = _user_state(request)
    items = []
    for pl in state.get("playlists") or []:
        if not isinstance(pl, dict):
            continue
        tracks = [t for t in (pl.get("tracks") or []) if isinstance(t, dict)]
        items.append(
            {
                "id": str(pl.get("id") or ""),
                "name": str(pl.get("name") or "Playlista"),
                "tracks_count": len(tracks),
                "tracks_text": " ".join(str(t.get("title") or "") for t in tracks[:20]),
            }
        )
    return music_search.search_catalog(
        items, query, name_keys=("name",), field_weights={"name": 20.0, "tracks_text": 3.0}, limit=limit
    )


async def _search_all(query: str, limit: int, offset: int, request) -> dict:
    """One round-trip for the client: tracks + podcasts + radio + library + playlists.

    Catalogs/library/playlists are *optional* sections: a broken or unreadable
    catalog file must never fail the whole search (that produced HTTP 500 and
    “Brak wyników” in the app even though YouTube tracks were available).
    """

    async def optional_section(name: str, func, *args) -> List[dict]:
        try:
            return await asyncio.to_thread(func, *args)
        except Exception as exc:  # HTTPException 500 from a broken catalog included
            logger.warning("music search: %s section unavailable: %s", name, exc)
            return []

    tracks_task = asyncio.create_task(_search_tracks(query, limit, offset))
    podcasts_task = asyncio.create_task(optional_section("podcasts", _search_podcasts, query, 8))
    radio_task = asyncio.create_task(optional_section("radio", _search_radio, query, 8))
    library_task = asyncio.create_task(optional_section("library", _search_library, query, 8))
    tracks, podcasts, stations, library = await asyncio.gather(tracks_task, podcasts_task, radio_task, library_task)
    playlists = await optional_section("playlists", _search_playlists, request, query, 8)

    def section(items: List[dict]) -> dict:
        return {"items": items, "total": len(items)}

    return {
        "query": query,
        "tracks": tracks,
        "podcasts": section(podcasts),
        "radio": section(stations),
        "library": section(library),
        "playlists": section(playlists),
        "cached": tracks.get("cached", False),
    }


async def search_suggest(request, q: str, limit: int = 8) -> dict:
    """Instant suggestions from local catalogs (no yt-dlp, safe to call per keystroke)."""
    query = q.strip()
    podcasts, stations, library = await asyncio.gather(
        asyncio.to_thread(_search_podcasts, query, limit),
        asyncio.to_thread(_search_radio, query, limit),
        asyncio.to_thread(_search_library, query, limit),
    )
    playlists = _search_playlists(request, query, limit)

    buckets: List[List[dict]] = [
        [
            {
                "type": "podcast",
                "id": p["id"],
                "title": p["name"],
                "subtitle": p.get("author") or p.get("category") or "Podcast",
                "image": p.get("cover_url") or "",
                "rss_url": p["rss_url"],
            }
            for p in podcasts
        ],
        [
            {
                "type": "radio",
                "id": s["id"],
                "title": s["name"],
                "subtitle": s.get("category") or "Radio",
                "image": s.get("logo") or "",
                "stream_url": s["stream_url"],
            }
            for s in stations
        ],
        [
            {
                "type": "playlist",
                "id": pl["id"],
                "title": pl["name"],
                "subtitle": f"{pl['tracks_count']} utworów",
                "image": "",
            }
            for pl in playlists
        ],
        [
            {
                "type": "library",
                "id": t.get("video_id") or t.get("name"),
                "title": t.get("title") or t.get("name"),
                "subtitle": t.get("artist") or "Biblioteka",
                "image": _proxy_artwork(t.get("thumbnail")),
                "file_url": t.get("url") or "",
            }
            for t in library
        ],
    ]

    # Round-robin so one source cannot crowd out the others.
    items: List[dict] = []
    while len(items) < limit and any(buckets):
        for bucket in buckets:
            if bucket and len(items) < limit:
                items.append(bucket.pop(0))
    return {"query": query, "items": items}


async def unified_search(query: str, limit: int, offset: int, type: str, request) -> dict:
    """Flat YouTube search (yt-dlp ``ytsearchN:``) with local ranking.

    ``type=all`` additionally matches the podcast catalog, radio catalog, the
    downloaded library and the user's playlists — one request for the whole
    search screen. ``type=track`` (default) keeps the original response shape.
    """
    try:
        if type == "all":
            return await _search_all(query, limit, offset, request)
        tracks = await _search_tracks(query, limit, offset)
    except HTTPException:
        raise
    except Exception as exc:  # yt_dlp.utils.DownloadError & friends
        logger.warning("music search failed for %r: %s", query, exc)
        raise HTTPException(status_code=502, detail=f"Wyszukiwanie nie powiodło się: {exc}") from exc
    return {
        "query": query,
        "results": tracks["items"],
        "total": tracks["total"],
        "has_more": tracks["has_more"],
        "offset": offset,
        "cached": tracks["cached"],
    }
