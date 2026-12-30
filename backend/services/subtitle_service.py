"""EthOS NAS — subtitle auto-fetch from OpenSubtitles.com (issue #160).

Provider decision: **OpenSubtitles.com REST API v5**. It is the largest
subtitle database with a free API key and a stable JSON contract; the legacy
XML-RPC endpoint is deprecated. The API key lives in `settings.SUBTITLE_API_KEY`
(`ETHOS_SUBTITLE_API_KEY`, also readable from `.env`) and is never logged or
returned by any endpoint — outbound URLs are built without it where possible
and error messages never include request URLs (they may carry the key).

Flow: the router sanitizes the video path, this service derives a search query
from the file name, calls the provider, and downloads + caches the chosen
subtitle under `<DATA_DIR>/subtitles/` so repeated fetches stay offline.
Sibling `.srt`/`.vtt` files keep working untouched (`/api/videos/subtitles`).

No router imports here (services must not import routers).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from backend.config import settings

logger = logging.getLogger("ethos-nas.services.subtitle_service")

PROVIDER_NAME = "opensubtitles"
API_BASE = "https://api.opensubtitles.com/api/v1"
ALLOWED_HOSTS = {"api.opensubtitles.com"}
USER_AGENT = "ethos-nas/1.0 (+https://github.com/SyncHot/ethos-nas)"
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_SUBTITLE_BYTES = 4 * 1024 * 1024
_TIMEOUT = 20

CACHE_DIR = Path(settings.DATA_DIR) / "subtitles"
OFFSET_FILE = Path(settings.DATA_DIR) / "subtitle_offsets.json"

# Release-noise tokens stripped before querying (resolution, codec, group…).
_NOISE_RE = re.compile(
    r"(?i)\b(2160p|1080p|720p|480p|576p|4k|uhd|x264|x265|h264|h265|hevc|"
    r"web-?dl|webrip|bluray|brrip|hdrip|dvdrip|dsr|remux|proper|repack|"
    r"extended|final|cut|internal)\b"
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


class SubtitleError(Exception):
    """Provider/config failure. Message never contains credentials or URLs."""


class SubtitleNotConfigured(SubtitleError):
    """No API key configured — the feature is off until one is set."""


def configured() -> bool:
    return bool(settings.SUBTITLE_API_KEY)


def status() -> dict:
    """Config-safe view for the UI (never includes the key itself)."""
    return {
        "provider": PROVIDER_NAME,
        "configured": configured(),
        "language": settings.SUBTITLE_LANGUAGE,
    }


# ── query derivation ─────────────────────────────────────────────────────────


def search_query(video_path: str) -> tuple[str, int | None]:
    """(title, year) guessed from a video file name — reuse the metadata parser."""
    from backend.services.video_metadata import parse_video_name

    parsed = parse_video_name(os.path.basename(video_path)) or {}
    title = str(parsed.get("title") or "").strip()
    if not title:
        title = os.path.splitext(os.path.basename(video_path))[0].strip()
    year = parsed.get("year")
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    if year is not None and not (1900 <= year <= 2100):
        year = None
    return title[:120], year


def _clean_query(title: str) -> str:
    """Strip release noise so 'Movie.2024.1080p.x264' queries as 'Movie'."""
    cleaned = _NOISE_RE.sub(" ", title)
    cleaned = _YEAR_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[\._]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:120] or title[:120]


# ── HTTP (HTTPS-only, host allowlist, no secrets in errors) ──────────────────


def _check_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise SubtitleError(f"{PROVIDER_NAME}: unexpected endpoint")


def _request(
    url: str, *, headers: dict | None = None, method: str = "GET", data: bytes | None = None
) -> tuple[int, bytes, dict]:
    _check_url(url)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Api-Key", settings.SUBTITLE_API_KEY)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read(MAX_SUBTITLE_BYTES + 1)
            return int(getattr(resp, "status", 200) or 200), body, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        # Never include the URL or headers: they may carry the API key.
        raise SubtitleError(f"{PROVIDER_NAME}: HTTP {int(getattr(exc, 'code', 0) or 0)}") from None
    except SubtitleError:
        raise
    except Exception as exc:  # network/TLS/timeout — type name only, no URL
        raise SubtitleError(f"{PROVIDER_NAME}: request failed ({type(exc).__name__})") from None


def _get_json(url: str):
    status_code, body, _ = _request(url)
    if len(body) > MAX_JSON_BYTES:
        raise SubtitleError(f"{PROVIDER_NAME}: response too large")
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        raise SubtitleError(f"{PROVIDER_NAME}: invalid JSON") from None


# ── search ───────────────────────────────────────────────────────────────────


def search(video_path: str, language: str | None = None) -> list[dict]:
    """Candidate subtitles for one video file (provider results, normalized)."""
    if not configured():
        raise SubtitleNotConfigured("Subtitle provider is not configured")
    title, year = search_query(video_path)
    # Determine if series for provider selection
    from backend.services.video_metadata import parse_video_name
    parsed = parse_video_name(os.path.basename(video_path)) or {}
    kind = parsed.get("kind", "movie")
    provider_name = "addic7ed" if kind == "episode" else PROVIDER_NAME
    query = _clean_query(title)
    if not query:
        return []
    lang = (language or settings.SUBTITLE_LANGUAGE or "en").strip().lower()[:8]
    params = {"query": query, "languages": lang}
    if year:
        params["year"] = str(year)
    url = f"{API_BASE}/subtitles?{urllib.parse.urlencode(params)}"
    data = _get_json(url)
    out: list[dict] = []
    for item in (data.get("data") or [])[:25]:
        attrs = item.get("attributes") or {}
        sub_id = str(attrs.get("id") or "").strip()
        if not sub_id:
            continue
        out.append(
            {
                "id": sub_id,
                "name": str(attrs.get("name") or attrs.get("file_name") or f"subtitle {sub_id}")[:200],
                "language": str((attrs.get("language") or "").strip().lower())[:8] or lang,
                "provider": provider_name,
            }
        )
    logger.info("Subtitle search for %r: %s candidate(s)", title, len(out))
    return out


# ── download + cache ─────────────────────────────────────────────────────────


def _srt_to_vtt(srt: str) -> str:
    """Minimal SRT → WebVTT conversion (mirrors offline.js `srtToVtt`)."""
    body = srt.replace("\r", "").lstrip("\ufeff")
    out = ["WEBVTT", ""]
    for block in body.split("\n\n"):
        lines = block.split("\n")
        if not lines:
            continue
        i = 0
        if lines[0].strip().isdigit():
            i = 1
        if not lines[i] or "-->" not in lines[i]:
            continue
        timing = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", lines[i])
        out.append(timing)
        out.extend(lines[i + 1 :])
        out.append("")
    return "\n".join(out)


def _cache_path(sub_id: str) -> Path:
    digest = hashlib.sha256(f"{PROVIDER_NAME}:{sub_id}".encode()).hexdigest()[:32]
    return CACHE_DIR / f"{digest}.srt"


def _sweep_cache() -> None:
    """Keep the cache bounded (LRU by mtime) — never grows without limit."""
    try:
        files = sorted(CACHE_DIR.glob("*.srt"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in files[settings.SUBTITLE_CACHE_MAX_FILES :]:
        try:
            stale.unlink()
        except OSError:
            # A stale cache file that cannot be deleted is harmless — the
            # sweep runs again on the next fetch.
            pass


def _load_offsets() -> dict:
    try:
        with open(OFFSET_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_offsets(data: dict) -> None:
    try:
        OFFSET_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(OFFSET_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        logger.warning("Could not save subtitle offsets", exc_info=True)


def get_offset(video_path: str) -> float:
    return float(_load_offsets().get(video_path, 0))


def set_offset(video_path: str, offset_seconds: float) -> None:
    data = _load_offsets()
    data[video_path] = float(offset_seconds)
    _save_offsets(data)


def _adjust_timestamp(ts: str, offset_seconds: float, fmt: str) -> str:
    # ts like 00:00:01,000 or 00:00:01.000
    if fmt == "srt":
        m = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})", ts)
        if not m:
            return ts
        h, m_, s, ms = map(int, m.groups())
        total_ms = h*3600000 + m_*60000 + s*1000 + ms + int(offset_seconds*1000)
        if total_ms < 0:
            total_ms = 0
        h2 = total_ms // 3600000
        total_ms %= 3600000
        m2 = total_ms // 60000
        total_ms %= 60000
        s2 = total_ms // 1000
        ms2 = total_ms % 1000
        return f"{h2:02d}:{m2:02d}:{s2:02d},{ms2:03d}"
    else:  # vtt
        m = re.match(r"(\d{2}):(\d{2}):(\d{2})\.(\d{3})", ts)
        if not m:
            return ts
        h, m_, s, ms = map(int, m.groups())
        total_ms = h*3600000 + m_*60000 + s*1000 + ms + int(offset_seconds*1000)
        if total_ms < 0:
            total_ms = 0
        h2 = total_ms // 3600000
        total_ms %= 3600000
        m2 = total_ms // 60000
        total_ms %= 60000
        s2 = total_ms // 1000
        ms2 = total_ms % 1000
        return f"{h2:02d}:{m2:02d}:{s2:02d}.{ms2:03d}"


def _apply_offset_to_vtt(vtt_text: str, offset_seconds: float) -> str:
    if offset_seconds == 0:
        return vtt_text
    # Adjust each timestamp line containing '-->'
    def repl(match):
        line = match.group(0)
        # find timestamps
        parts = line.split("-->")
        if len(parts) != 2:
            return line
        start = parts[0].strip()
        end = parts[1].strip()
        new_start = _adjust_timestamp(start, offset_seconds, "vtt")
        new_end = _adjust_timestamp(end, offset_seconds, "vtt")
        return f"{new_start} --> {new_end}"
    return re.sub(r"\d{2}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}\.\d{3}", repl, vtt_text)


def fetch(sub_id: str, video_path: str | None = None) -> dict:
    """Download one subtitle by provider id; cached after the first fetch.

    Returns ``{"name", "language", "text"}`` with the text converted to WebVTT
    when the source is SRT (the player renders VTT tracks only).
    """
    if not configured():
        raise SubtitleNotConfigured("Subtitle provider is not configured")
    sub_id = str(sub_id).strip()
    if not sub_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sub_id):
        raise SubtitleError("Invalid subtitle id")

    cached = _cache_path(sub_id)
    offset_seconds = 0.0
    if video_path:
        offset_seconds = get_offset(video_path)

    if cached.is_file():
        try:
            text = cached.read_text(encoding="utf-8", errors="replace")
            if text.strip():
                logger.info("Subtitle %s served from cache", sub_id)
                if offset_seconds != 0:
                    text = _apply_offset_to_vtt(text, offset_seconds)
                return {"name": cached.stem, "language": "", "text": text, "cached": True}
        except OSError:
            # Unreadable cache entry: fall through and re-download below.
            pass

    # The download-link endpoint expects a JSON body with the file id.
    payload = json.dumps({"file_id": int(sub_id) if sub_id.isdigit() else sub_id}).encode()
    _status, body, _headers = _request(
        f"{API_BASE}/download",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        link_data = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        raise SubtitleError(f"{PROVIDER_NAME}: invalid JSON") from None
    link = str((link_data or {}).get("link") or "").strip()
    if not link:
        raise SubtitleError(f"{PROVIDER_NAME}: no download link")

    _, raw, headers = _request(link)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise SubtitleError(f"{PROVIDER_NAME}: subtitle too large")
    text = raw.decode("utf-8", "replace")
    if not text.strip():
        raise SubtitleError(f"{PROVIDER_NAME}: empty subtitle")

    name = str((link_data or {}).get("file_name") or f"subtitle-{sub_id}.srt")[:200]
    language = str((headers.get("Content-Language") or "")).strip().lower()[:8]

    # Convert SRT → WebVTT once, so the cached copy is exactly what plays.
    vtt = _srt_to_vtt(text) if not text.lstrip().startswith("WEBVTT") else text

    # Apply offset for this video if configured
    if offset_seconds != 0:
        vtt = _apply_offset_to_vtt(vtt, offset_seconds)

    # Sidecar naming convention: save next to video with stem naming
    sidecar_path = None
    if video_path:
        try:
            folder = os.path.dirname(video_path)
            stem = os.path.splitext(os.path.basename(video_path))[0]
            # Prefer language suffix if available, else generic
            lang_suffix = f".{language}" if language else ""
            sidecar_name = f"{stem}{lang_suffix}.vtt"
            sidecar_path = Path(folder) / sidecar_name
            # Write sidecar file for player convention
            sidecar_path.write_text(vtt, encoding="utf-8")
            logger.info("Subtitle sidecar written to %s", sidecar_path)
        except OSError:
            logger.warning("Could not write sidecar subtitle", exc_info=True)
            sidecar_path = None

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cached.write_text(vtt, encoding="utf-8")
        _sweep_cache()
    except OSError:
        logger.warning("Could not cache subtitle %s", sub_id, exc_info=True)
    logger.info("Fetched subtitle %s (%s bytes)", name, len(vtt))
    return {"name": name, "language": language, "text": vtt, "cached": False}


# Sibling subtitle files the player can attach without a provider search.
SUBTITLE_EXTS = {".srt", ".vtt"}


def sibling_subtitles(abs_path: str) -> list[dict]:
    """Sibling .srt/.vtt files next to the video (same-stem match preferred).

    Extracted from ``routers/video_station.py`` (#197). A filesystem failure
    here must never break the caller — an unreadable folder simply reports no
    subtitles.
    """
    folder = os.path.dirname(abs_path)
    stem = os.path.splitext(os.path.basename(abs_path))[0]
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
