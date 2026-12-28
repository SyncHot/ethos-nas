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
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from backend.services import music_library, package_client, pressure_guard, task_registry

logger = logging.getLogger("ethos-nas.services.ytdlp_service")

MUSIC_ENGINE = "ethos-music-engine"
# The /music PWA is English-first, so this detail is ONE English sentence with
# the install instruction; clients show it as-is and must not append a second
# instruction on top (issue #379 — duplicated, mixed-language toast).
ENGINE_MISSING = 'Music Engine is not installed — install the "Music Engine" package from Packages.'

# Resolved stream URLs expire on YouTube's side; keep them short-lived.
STREAM_CACHE_TTL_SEC = 30 * 60
# Prefer direct HTTP(S) media only: YouTube's web_music/web_embedded clients now
# return HLS manifests (m3u8_native) for the best video format, and a browser
# <audio> element cannot play a playlist relayed as audio/mp4 (#388). Selecting
# protocol=https (with http as legacy fallback) picks the progressive format 18
# (direct videoplayback) that all browsers can stream with Range requests.
STREAM_FORMAT = (
    "bestaudio[ext=m4a][protocol=https]/bestaudio[protocol=https]/"
    "best[protocol=https]/bestaudio[ext=m4a][protocol=http]/best[protocol=http]"
)
stream_cache: Dict[str, Tuple[str, str, float]] = {}  # video_id -> (url, content_type, expires_at)
STREAM_CACHE_MAX = 256  # resolved stream URLs kept at most

# Request models for the download endpoints (the router imports them for its
# endpoint signatures — P2-04 moved them next to the code that validates them).


class MusicDownloadRequest(BaseModel):
    """One track to download — an id, a YouTube URL, or both."""

    model_config = {"extra": "forbid"}
    video_id: str = Field(default="", max_length=32)
    url: str = Field(default="", max_length=2048)

    @model_validator(mode="after")
    def _require_source(self):
        if not self.video_id.strip() and not self.url.strip():
            raise ValueError("Podaj video_id lub url")
        return self


class MusicBatchDownloadRequest(BaseModel):
    """Ids for a bulk download; invalid ids are dropped, the rest are capped."""

    model_config = {"extra": "forbid"}
    video_ids: list[str] = Field(default_factory=list, max_length=100)


_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})")


def extract_video_id(video_id: str, url: str) -> str:
    """Video id from an explicit id or a YouTube URL (empty when neither works)."""
    vid = (video_id or "").strip()
    if not vid and url:
        m = _VIDEO_ID_RE.search(url)
        vid = m.group(1) if m else ""
    return vid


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


def _is_hls_stream(url: str, ext: str = "") -> bool:
    """True when a resolved URL is an HLS playlist rather than direct media."""
    low = str(url or "").lower()
    if str(ext or "").lower() in ("m3u8", "m3u"):
        return True
    return "/hls_playlist/" in low or ".m3u8" in low


# ── Single-flight resolve (#731) ──────────────────────────────────────
# Warm-up (``/api/music/resolve``), playback (``/api/music/stream``) and the
# proxy's retry can all ask for the same video within milliseconds. Fired
# separately, each one runs its own yt-dlp extraction — duplicate work that
# also multiplies the odds of a YouTube bot-check. The first caller resolves;
# concurrent callers wait for its result (or failure) instead.
_inflight_guard = threading.Lock()
_inflight: Dict[str, Dict[str, Any]] = {}  # video_id -> {"event", "info", "error"}


def _cache_stream(video_id: str, url: str, ext: str) -> None:
    """Store a resolved stream URL (IP-bound, short-lived) under the hard cap."""
    now = time.time()
    ctype = f"audio/{'mp4' if ext in ('m4a', 'aac', 'mp4') else 'webm'}"
    stream_cache[video_id] = (url, ctype, now + STREAM_CACHE_TTL_SEC)
    if len(stream_cache) > STREAM_CACHE_MAX:
        for stale in [key for key, value in stream_cache.items() if value[2] <= now]:
            stream_cache.pop(stale, None)
        # Every entry may still be fresh — hard-cap with the oldest inserts so
        # a long listening session cannot grow the cache without bound.
        while len(stream_cache) > STREAM_CACHE_MAX:
            stream_cache.pop(next(iter(stream_cache)), None)


def _resolve_shared(video_id: str) -> dict:
    """Engine ``/resolve`` in the playback format — single-flight per video.

    The leader performs the extraction, validates it and populates
    ``stream_cache``; waiters receive the same info dict or the same error.
    Both ``resolve_stream`` (playback) and ``resolve_any`` (warm-up / debug)
    go through here, so one track is never extracted twice at once (#731).
    """
    with _inflight_guard:
        flight = _inflight.get(video_id)
        if flight is None:
            flight = {"event": threading.Event(), "info": None, "error": None}
            _inflight[video_id] = flight
            leader = True
        else:
            leader = False

    if not leader:
        flight["event"].wait()
        if flight["error"] is not None:
            raise flight["error"]
        return flight["info"]

    try:
        info = resolve(video_id, fmt=STREAM_FORMAT)
        url = str(info.get("url") or "")
        if not url:
            raise HTTPException(status_code=502, detail="YouTube nie zwróciła strumienia dla tego utworu")
        if _is_hls_stream(url, info.get("ext") or ""):
            # Never cache or relay an HLS playlist as audio/mp4: <audio> just stops
            # silently. The engine's direct-format selector should prevent this.
            logger.warning("music: engine returned HLS playlist for %r — refusing to cache", video_id)
            raise HTTPException(status_code=502, detail="Silnik zwrócił playlistę HLS zamiast bezpośredniego strumienia")
    except BaseException as exc:  # noqa: BLE001 — waiters must see the failure too
        flight["error"] = exc
        flight["event"].set()
        with _inflight_guard:
            _inflight.pop(video_id, None)
        raise

    _cache_stream(video_id, url, str(info.get("ext") or ""))
    flight["info"] = info
    flight["event"].set()
    with _inflight_guard:
        _inflight.pop(video_id, None)
    return info


def resolve_stream(video_id: str) -> Tuple[str, str]:
    """Cached stream URL + content type for the proxy endpoint (single-flight)."""
    now = time.time()
    hit = stream_cache.get(video_id)
    if hit and hit[2] > now:
        return hit[0], hit[1]
    info = _resolve_shared(video_id)
    return str(info["url"]), f"audio/{'mp4' if info['ext'] in ('m4a', 'aac', 'mp4') else 'webm'}"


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


async def resolve_any(video_id: Optional[str], url: Optional[str]) -> dict:
    """Metadata + direct stream URL for one video (debug / advanced clients).

    Resolves in the playback format through the single-flight path and
    populates ``stream_cache``, so the PWA's warm-up calls (upcoming tracks,
    top search results) turn the next ``/api/music/stream`` into a cache hit
    instead of a second yt-dlp extraction (#731). Metadata + URL only — no
    audio bytes are fetched or stored anywhere.
    """
    vid = extract_video_id(video_id or "", url or "")
    if not vid:
        raise HTTPException(status_code=422, detail="Podaj video_id lub url")
    try:
        return await asyncio.to_thread(_resolve_shared, vid)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("music resolve failed for %r: %s", vid, exc)
        raise HTTPException(status_code=502, detail=f"Rozpoznawanie nie powiodło się: {exc}") from exc


async def download_any(video_id: str, url: str) -> dict:
    """Download a track to the NAS music folder (m4a when ffmpeg is present)."""
    vid = extract_video_id(video_id, url)
    if not vid:
        raise HTTPException(status_code=422, detail="Podaj video_id lub url")
    try:
        return await asyncio.to_thread(download, vid)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("music download failed for %r: %s", vid, exc)
        raise HTTPException(status_code=502, detail=f"Pobieranie nie powiodło się: {exc}") from exc


# ── Batch download (cała playlista → biblioteka NAS) ────────────────────────
# Parallel workers are the main speedup: each track is network-bound (YouTube
# extraction + Google CDN), so 3 concurrent downloads ≈ 3x faster than a
# sequential loop without meaningfully loading the uplink.
DOWNLOAD_CONCURRENCY = 3
MAX_BATCH_SIZE = 100

_batch_state: Dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "failed": 0,
    # video_id -> {"status": queued|downloading|done|failed, "title", "error"}
    "items": {},
}


async def _batch_worker(sem: asyncio.Semaphore, video_id: str) -> None:
    async with sem:
        item = _batch_state["items"][video_id]  # type: ignore[index]
        if not await pressure_guard.wait_until_ok():
            item["status"] = "failed"
            item["error"] = "The NAS is low on memory — try again later"
            _batch_state["failed"] += 1
            return
        item["status"] = "downloading"
        try:
            result = await asyncio.to_thread(download, video_id)
            item["status"] = "done"
            item["title"] = str(result.get("title") or "")
            _batch_state["done"] += 1
        except Exception as exc:  # noqa: BLE001 — per-track failure must not kill the batch
            logger.warning("music batch download failed for %r: %s", video_id, exc)
            item["status"] = "failed"
            item["error"] = str(exc)[:200]
            _batch_state["failed"] += 1


async def start_batch(payload: MusicBatchDownloadRequest) -> dict:
    """Queue a bulk download (e.g. an entire playlist) into the NAS library.

    Runs up to ``DOWNLOAD_CONCURRENCY`` downloads in parallel and returns
    immediately — poll ``progress()`` for status. Tracks already present in
    the library are detected per-track and finish instantly.
    """
    if _batch_state["running"]:
        raise HTTPException(status_code=409, detail="Inne pobieranie zbiorcze jest już w toku")
    ids = [str(v).strip() for v in payload.video_ids]
    ids = list(dict.fromkeys(i for i in ids if re.fullmatch(r"[A-Za-z0-9_-]{11}", i)))
    if not ids:
        raise HTTPException(status_code=422, detail="Podaj listę video_ids")
    if len(ids) > MAX_BATCH_SIZE:
        raise HTTPException(status_code=422, detail=f"Maksymalnie {MAX_BATCH_SIZE} utworów na raz")

    _batch_state.update(
        {
            "running": True,
            "total": len(ids),
            "done": 0,
            "failed": 0,
            "items": {vid: {"status": "queued", "title": "", "error": ""} for vid in ids},
        }
    )

    sem = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
    tasks = [asyncio.create_task(_batch_worker(sem, vid)) for vid in ids]

    async def _finish() -> None:
        await asyncio.gather(*tasks, return_exceptions=True)
        _batch_state["running"] = False

    task_registry.spawn(_finish(), name="music-batch-finish")
    logger.info("music batch download started: %d tracks (concurrency=%d)", len(ids), DOWNLOAD_CONCURRENCY)
    return {"queued": len(ids)}


def progress() -> dict:
    """Status of the current (or last finished) batch download."""
    items: Dict[str, dict] = _batch_state["items"]  # type: ignore[assignment]
    return {
        "running": bool(_batch_state["running"]),
        "total": int(_batch_state["total"]),
        "done": int(_batch_state["done"]),
        "failed": int(_batch_state["failed"]),
        "items": {vid: dict(it) for vid, it in items.items()},
    }
