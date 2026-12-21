"""EthOS NAS — media relay pipes for the music router (stream / episode / chapters / thumb).

Extracted from ``routers/music.py`` (TODO.md P2-04). The SSRF guard itself
(``_validate_public_url`` / ``_open_public_media``) stays in the router — the
white-box tests patch it there and the guard is security-critical — so every
relay function here takes the opener (and, where tests cap them, the size limit)
as a parameter instead of importing it.

Nothing is written to disk for episode audio: bytes are relayed. YouTube stream
URLs are IP-bound, so clients always consume audio through ``stream_response``.
"""

import asyncio
import base64
import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Optional, Tuple

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from backend.services import shutdown_state, ytdlp_service

logger = logging.getLogger("ethos-nas.services.music_media_proxy")

# ── /stream proxy (YouTube audio, Range-capable) ─────────────────────
# Stream format for the /stream proxy: prefer AAC (m4a) because it plays in
# every browser — Chrome, Firefox *and* Safari. Plain `bestaudio` picks
# webm/Opus, which Safari cannot decode at all.
#
# YouTube rotates which player clients are allowed per video/IP: some videos
# refuse the default client ("This video is not available") while serving the
# same request from another one (yt-dlp issue #11528). The engine package owns
# the client fallback list; the core only chooses the stream format.

# Google's CDN closes long-lived connections; if the upstream ends before we
# have delivered the whole file, re-open with a Range from where we stopped.
MAX_RECONNECTS = 5

# YouTube bot-checks ("Sign in to confirm you're not a bot") and transient
# engine hiccups hit individual resolve requests at random (#268): one more
# attempt after a short pause recovers the vast majority before the player
# ever sees a 502 — without it a single unlucky request ends in "Could not
# play… Check your connection" even though the next attempt would succeed.
RESOLVE_RETRY_DELAY_SEC = 1.2


def _open_upstream(url: str, range_spec: Optional[str]):
    """Blocking open of an upstream URL (optional ``Range`` value).

    60 s per-read timeout: a stalled YouTube connection raises instead of
    hanging forever — the caller treats that as a reconnectable drop.
    """
    headers = {"User-Agent": "Mozilla/5.0 (EthOS NAS music proxy)"}
    if range_spec:
        headers["Range"] = range_spec
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=60)


def _total_size(resp) -> Optional[int]:
    """Total media size from Content-Range (206) or Content-Length (200)."""
    cr = resp.headers.get("Content-Range") or ""
    if "/" in cr:
        try:
            return int(cr.rsplit("/", 1)[1])
        except ValueError:
            pass  # intentional: a failure here must not break the caller
    cl = resp.headers.get("Content-Length")
    if cl:
        try:
            return int(cl)
        except ValueError:
            pass  # intentional: a failure here must not break the caller
    return None


async def _resolve_with_retry(video_id: str) -> Tuple[str, str]:
    """``ytdlp_service.resolve_stream`` with one bounded retry for transient failures.

    A 503 (engine package not installed) is passed through untouched — no
    retry can help there. Every other failure (bot-check 502 from the engine,
    a connection reset, …) gets exactly one more attempt after a short pause;
    if that also fails the original HTTPException surfaces to the client.
    """
    try:
        return await asyncio.to_thread(ytdlp_service.resolve_stream, video_id)
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
        logger.warning("music stream resolve failed for %r (%s) — retrying once", video_id, exc.detail)
    except Exception as exc:  # noqa: BLE001 — any transport error is retryable once
        logger.warning("music stream resolve failed for %r: %s — retrying once", video_id, exc)
    await asyncio.sleep(RESOLVE_RETRY_DELAY_SEC)
    try:
        return await asyncio.to_thread(ytdlp_service.resolve_stream, video_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("music stream resolve failed for %r after retry: %s", video_id, exc)
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać strumienia: {exc}") from exc


async def stream_response(request: Request, video_id: str):
    """Proxy the audio stream with Range support.

    Clients (ExoPlayer / <audio>) always play through this endpoint — YouTube
    URLs are bound to the NAS IP that resolved them. Robustness:

    - expired cached URL (upstream 403/410) → cache invalidated, re-resolved,
      retried once before giving up;
    - upstream connection dropped mid-track → re-opened with ``Range`` from
      the last delivered byte (Google's CDN closes long connections), so the
      client keeps playing instead of hitting a media error.
    """
    upstream_url, ctype = await _resolve_with_retry(video_id)

    range_header = request.headers.get("range", "")

    # Suffix ranges (``bytes=-N``, i.e. "last N bytes" — sent by some players to
    # probe the file tail) are rejected by Google's CDN with 416, so convert
    # them into an absolute range using the total size probed from upstream.
    m_suffix = re.match(r"bytes=-(\d+)$", range_header) if range_header else None
    if m_suffix:
        try:
            probe = await asyncio.to_thread(_open_upstream, upstream_url, "bytes=0-0")
            try:
                total_probe = _total_size(probe)
            finally:
                probe.close()
        except Exception:
            total_probe = None
        if total_probe:
            range_header = f"bytes={max(0, total_probe - int(m_suffix.group(1)))}-"
        else:  # size unknown — serve the whole stream instead of failing
            range_header = ""

    # Absolute offset of this request (for mid-stream resume) and whether the
    # client asked for an *unbounded* range — only those can be resumed.
    m_range = re.match(r"bytes=(\d+)-$", range_header) if range_header else None
    base_start = int(m_range.group(1)) if m_range else 0
    # Only unbounded requests (no Range, or ``bytes=N-``) can be resumed.
    resumable = (not range_header) or bool(re.match(r"bytes=\d+-$", range_header))

    upstream: Any = None
    for attempt in range(2):
        try:
            upstream = await asyncio.to_thread(_open_upstream, upstream_url, range_header or None)
            break
        except urllib.error.HTTPError as e:
            if e.code == 416:
                cr = e.headers.get("Content-Range") or ""
                return Response(status_code=416, headers={"Content-Range": cr} if cr else {})
            if e.code in (403, 410) and attempt == 0:
                # Cached stream URL expired on YouTube's side — drop it and re-resolve.
                logger.info("music stream URL for %s rejected (HTTP %d) — re-resolving", video_id, e.code)
                ytdlp_service.stream_cache.pop(video_id, None)
                try:
                    upstream_url, ctype = await asyncio.to_thread(ytdlp_service.resolve_stream, video_id)
                    continue
                except Exception as exc2:
                    raise HTTPException(status_code=502, detail=f"Nie udało się pobrać strumienia: {exc2}") from exc2
            raise HTTPException(status_code=502, detail=f"Błąd strumienia YouTube (HTTP {e.code})") from e
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Nie udało się połączyć z YouTube: {exc}") from exc
    if upstream is None:  # pragma: no cover — the loop either assigns or raises
        raise HTTPException(status_code=502, detail="Serwer nie zwrócił odpowiedzi")

    status = getattr(upstream, "status", 200)
    total = _total_size(upstream)
    headers = {"Content-Type": ctype, "Accept-Ranges": "bytes"}
    content_range = upstream.headers.get("Content-Range")
    if content_range:
        headers["Content-Range"] = content_range
    content_length = upstream.headers.get("Content-Length")
    if content_length:
        headers["Content-Length"] = content_length

    async def _pipe():
        nonlocal upstream, upstream_url, ctype
        sent = 0
        for attempt in range(MAX_RECONNECTS + 1):
            try:
                while True:
                    chunk = await asyncio.to_thread(upstream.read, 262144)
                    if not chunk:
                        break
                    if shutdown_state.is_set():
                        # Server stopping: end the body instead of reconnecting;
                        # the player resumes with a range request afterwards.
                        return
                    yield chunk
                    sent += len(chunk)
            except (OSError, urllib.error.URLError) as exc:
                logger.warning("music stream for %s interrupted at byte %d (%s)", video_id, base_start + sent, exc)
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass  # best-effort cleanup — nothing to report

            # Done? (normal EOF, or client asked for a bounded range that just finished)
            if not resumable or total is None or base_start + sent >= total:
                return
            if attempt == MAX_RECONNECTS:
                logger.error(
                    "music stream for %s gave up after %d reconnects at byte %d/%d",
                    video_id,
                    MAX_RECONNECTS,
                    base_start + sent,
                    total,
                )
                return

            # Upstream dropped early — resume from where we stopped.
            await asyncio.sleep(0.5 * (attempt + 1))
            try:
                upstream = await asyncio.to_thread(_open_upstream, upstream_url, f"bytes={base_start + sent}-")
            except urllib.error.HTTPError as e:
                if e.code in (403, 410):
                    ytdlp_service.stream_cache.pop(video_id, None)
                    try:
                        upstream_url, ctype = await asyncio.to_thread(ytdlp_service.resolve_stream, video_id)
                        upstream = await asyncio.to_thread(_open_upstream, upstream_url, f"bytes={base_start + sent}-")
                    except Exception as exc2:
                        logger.error("music stream for %s re-resolve failed: %s", video_id, exc2)
                        return
                else:
                    logger.error(
                        "music stream for %s reconnect rejected (HTTP %d) at byte %d",
                        video_id,
                        e.code,
                        base_start + sent,
                    )
                    return
            except Exception as exc2:
                logger.error("music stream for %s reconnect failed: %s", video_id, exc2)
                return

    return StreamingResponse(_pipe(), status_code=status, headers=headers)


# ── Podcast episode audio (offline downloads) ────────────────────────
# Episode enclosures live on third-party CDNs, usually without CORS headers, so
# a browser cannot read them into a Blob and store them for offline playback.
# This relay lets the /music PWA download an episode the same way it downloads
# a track from /stream. The SSRF guard is mandatory — every URL and every
# redirect hop must resolve to a public address (the router's `_open_public_media`
# does that; it is passed in as `opener`).

EPISODE_AUDIO_MAX_BYTES = 400 * 1024 * 1024  # hard stop, ~400 MiB
_AUDIO_TYPES = ("audio/", "video/", "application/octet-stream", "binary/octet-stream")


async def episode_audio_response(request: Request, url: str, opener, max_bytes: int):
    """Relay a podcast enclosure so the PWA can store it for offline playback.

    Range requests are forwarded unchanged (``<audio>`` and the downloader use
    them), the payload size is capped and only audio-ish content types pass —
    an HTML error page from a CDN must not be cached as an episode.
    """
    range_header = request.headers.get("range", "")
    try:
        upstream = await asyncio.to_thread(opener, url, range_header or None)
    except HTTPException:
        raise
    except urllib.error.HTTPError as exc:
        logger.warning("music: episode audio rejected (HTTP %s): %s", exc.code, url[:200])
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać odcinka (HTTP {exc.code})") from exc
    except Exception as exc:
        logger.warning("music: episode audio failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać odcinka: {exc}") from exc
    if upstream is None:  # pragma: no cover — the helper raises instead of returning None
        raise HTTPException(status_code=502, detail="Serwer nie zwrócił odpowiedzi")

    ctype = (upstream.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()
    if not ctype.startswith(_AUDIO_TYPES):
        upstream.close()
        logger.warning("music: episode audio has non-audio type %r: %s", ctype, url[:200])
        raise HTTPException(status_code=502, detail="Adres nie zwrócił pliku audio")

    status = getattr(upstream, "status", 200)
    headers = {"Content-Type": ctype, "Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    for header in ("Content-Length", "Content-Range"):
        value = upstream.headers.get(header)
        if value:
            headers[header] = value

    async def _pipe():
        sent = 0
        try:
            while True:
                chunk = await asyncio.to_thread(upstream.read, 262144)
                if not chunk:
                    break
                if shutdown_state.is_set():
                    break  # server stopping — close the body, never hold the unit open
                sent += len(chunk)
                if sent > max_bytes:
                    logger.warning("music: episode audio truncated at %d bytes: %s", sent, url[:200])
                    break
                yield chunk
        except Exception as exc:  # noqa: BLE001 — a dropped CDN connection ends the body
            logger.warning("music: episode audio interrupted after %d bytes: %s", sent, exc)
        finally:
            try:
                upstream.close()
            except Exception:
                pass  # best-effort cleanup

    return StreamingResponse(_pipe(), status_code=status, headers=headers)


# ── Podcast chapters (podcast:chapters JSON) ─────────────────────────
# The chapters document lives on the publisher's host, so it goes through the
# same SSRF guard as episode audio and is capped like a cover.

CHAPTERS_MAX_BYTES = 1024 * 1024


async def chapters_response(url: str, opener):
    """Fetch and normalise a `podcast:chapters` JSON document."""
    try:
        upstream = await asyncio.to_thread(opener, url, None, "Adres rozdziałów")
    except HTTPException:
        raise
    except urllib.error.HTTPError as exc:
        logger.warning("music: chapters rejected (HTTP %s): %s", exc.code, url[:200])
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać rozdziałów (HTTP {exc.code})") from exc
    except Exception as exc:
        logger.warning("music: chapters failed: %s", exc)
        raise HTTPException(status_code=502, detail=f"Nie udało się pobrać rozdziałów: {exc}") from exc
    if upstream is None:  # pragma: no cover — the opener raises instead of returning None
        raise HTTPException(status_code=502, detail="Serwer nie zwrócił odpowiedzi")
    try:
        ctype = (upstream.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and "json" not in ctype and "text/plain" not in ctype:
            raise HTTPException(status_code=502, detail="Adres nie zwrócił JSON-a z rozdziałami")
        body = await asyncio.to_thread(upstream.read, CHAPTERS_MAX_BYTES + 1)
    finally:
        try:
            upstream.close()
        except Exception:
            pass  # best-effort cleanup
    if len(body) > CHAPTERS_MAX_BYTES:
        raise HTTPException(status_code=502, detail="Lista rozdziałów jest za duża")
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Nieprawidłowy JSON rozdziałów") from exc
    raw = payload.get("chapters") if isinstance(payload, dict) else payload
    out = []
    for entry in (raw or [])[:500]:
        if not isinstance(entry, dict):
            continue
        raw_start = entry.get("startTime", entry.get("start", entry.get("time")))
        try:
            start = max(0, int(float(str(raw_start if raw_start is not None else 0))))
        except (TypeError, ValueError):
            start = 0
        title = str(entry.get("title") or entry.get("name") or "").strip()
        if not title and not start:
            continue
        out.append({"start": start, "title": title or f"{start // 60}:{start % 60:02d}"})
    return {"chapters": out}


# ── Cover art relay (offline covers for the PWA) ─────────────────────
# YouTube (i.ytimg.com) and podcast CDNs serve images without CORS headers, so
# the browser cannot read them into a Blob and a downloaded track loses its
# cover offline. Same SSRF guard as the audio relay, images only, hard cap.

THUMB_MAX_BYTES = 5 * 1024 * 1024
_IMAGE_TYPES = (
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
    "image/bmp",
    "image/svg+xml",
    "image/x-icon",
    "image/vnd.microsoft.icon",
)
# Non-standard aliases CDNs send for JPEG (iTunes/CloudFront answer image/jpg);
# normalise to the canonical type so browsers never see image/jpg (#109).
_IMAGE_TYPE_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}

# Neutral 64×64 tile served instead of an error status when the upstream artwork
# is dead or unreadable: catalog covers rot over time and a 502 would surface as
# a console error in every window rendering it (#109). Never cached, so a
# recovered URL is retried on the next load.
THUMB_PLACEHOLDER = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAAzklEQVR42u3Q14HCMABEQfVGxkqW"
    "bANH7L+JPfXx9mMamLBtP5GFdf2KzAH4gGX5iMwB+IDe3yJzgAP6S2ShtZfIHNDaU2Rhnp"
    "+icwA+oNY/kTnAAfUhslDKQ2QOKOUuspDzXWQOyPkmspDSTWQOSGkTmQNi3ETmgBhXkYVp"
    "WkXmgGlaROaA63UR2QjoInPA5dJFNgKayBxwPjeRjYBZZA7AB5xOs8hGQBWZA47HKrIRUET"
    "mgMOhiGwEZJE5AB+w3yeROQAfsNtFkTmAHvAPuObRw4UM3gYAAAAASUVORK5CYII="
)


def _sniff_image_type(body: bytes) -> Optional[str]:
    """Identify an image from magic bytes when the Content-Type header is generic.

    Podcast CDNs (CloudFront staging, captivate.fm) answer valid JPEG/PNG data
    as ``application/octet-stream``; trusting the bytes over the header keeps
    those covers rendering instead of degrading to the placeholder (#109).
    """
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    if body[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"):
        return "image/x-icon"
    if body[:2] == b"BM":
        return "image/bmp"
    return None


async def thumb_response(url: str, opener, max_bytes: int):
    """Relay a cover image so the PWA can store it next to the audio Blob.

    Any upstream failure — dead URL, non-image body, SSRF rejection, oversize —
    answers with a neutral placeholder tile instead of an error status, so a
    rotted catalog entry never becomes a console error in a rendering window
    (#109). Failures are logged and the placeholder is never cached.
    """

    def _placeholder(reason: str) -> Response:
        logger.warning("music: thumb placeholder (%s): %s", reason, url[:200])
        return Response(content=THUMB_PLACEHOLDER, media_type="image/png", headers={"Cache-Control": "no-store"})

    try:
        upstream = await asyncio.to_thread(opener, url, None, "Adres okładki")
    except HTTPException as exc:
        return _placeholder(f"HTTP {exc.status_code}: {exc.detail}")
    except urllib.error.HTTPError as exc:
        return _placeholder(f"upstream HTTP {exc.code}")
    except Exception as exc:
        return _placeholder(f"fetch failed: {exc}")
    if upstream is None:  # pragma: no cover — the helper raises instead of returning None
        return _placeholder("no upstream response")

    try:
        ctype = (upstream.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ctype = _IMAGE_TYPE_ALIASES.get(ctype, ctype)
        body = await asyncio.to_thread(upstream.read, max_bytes + 1)
    finally:
        try:
            upstream.close()
        except Exception:
            pass  # best-effort cleanup

    if len(body) > max_bytes:
        return _placeholder(f"oversize ({len(body)} B)")
    if not ctype.startswith(_IMAGE_TYPES):
        # The header can be generic or wrong while the bytes are a real image
        # (CloudFront staging answers octet-stream); trust magic bytes (#109).
        sniffed = _sniff_image_type(body[:32])
        if not sniffed:
            return _placeholder(f"non-image type {ctype!r}")
        ctype = sniffed
    return Response(content=body, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})
