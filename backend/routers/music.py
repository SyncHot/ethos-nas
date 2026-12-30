"""EthOS NAS — Music router (thin wiring layer; TODO.md P2-04).

Backs the "Music" web app and the EthOS Music Android app. YouTube blocks
unofficial clients on phone IPs, so all yt-dlp work happens here on the NAS:

- ``GET  /api/music/search?q=``      — flat search (ytsearchN:) → track list
- ``GET  /api/music/resolve?video_id=|url=`` — metadata + direct stream URL
- ``GET  /api/music/stream?video_id=`` — **proxied** audio with HTTP Range
  support. YouTube stream URLs are bound to the resolving IP, so clients
  (phones, browsers) must always consume audio through this endpoint.
- ``POST /api/music/download``       — download bestaudio → m4a (ffmpeg) into
  the music folder; sidecar ``<file>.meta.json`` stores source metadata.
- ``GET  /api/music/library``        — list downloaded files + metadata
- ``DELETE /api/music/library/{name}`` — remove a file from the library

The logic lives in ``backend/services/`` (music_catalogs, music_state_service,
music_playlists, music_unified, music_media_proxy, music_library, ytdlp_service,
podcast_service, music_export, music_optimize); this module keeps the HTTP
surface, the SSRF guard for client-supplied media URLs and the historical
private names the white-box tests monkeypatch (``M._open_public_media``,
``M._proxy_artwork``, ``M._norm_track``, …).
"""

import asyncio
import ipaddress
import logging
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from backend.services import (
    music_catalogs,
    music_export,
    music_library,
    music_media_proxy,
    music_optimize,
    music_playlists,
    music_replaygain,
    music_state_service,
    music_unified,
    path_scope,
    podcast_service,
    ytdlp_service,
)
from backend.services.music_library import (
    MusicConfigRequest,
    MusicConfigResponse,
    MusicDeviceStateRequest,
)
from backend.services.music_optimize import MusicOptimizeRequest
from backend.services.music_state_service import (
    MusicLibraryState,
    PlaylistCreateRequest,
    PlaylistM3uRequest,
    PlaylistOrderRequest,
    PlaylistRenameRequest,
    PodcastSubscribeRequest,
    RadioStateRequest,
    RadioStateResponse,
    StateImportRequest,
    TrackEnvelope,
    TrackKeyRequest,
)
from backend.services.ytdlp_service import MusicBatchDownloadRequest, MusicDownloadRequest

# P2-04: the logic moved to services/. These historical private names stay so
# the white-box tests that monkeypatch them (``M._open_public_media`` etc.) are
# unchanged — guards follow the code.
ARTWORK_PROXY_PREFIX = music_catalogs.ARTWORK_PROXY_PREFIX
_proxy_artwork = music_catalogs.proxy_artwork
_normalise_state_artwork = music_catalogs.normalise_state_artwork
_load_radio_catalog = music_catalogs.load_radio_catalog
_load_podcast_catalog = music_catalogs.load_podcast_catalog
_norm_track = music_state_service.norm_track
_norm_podcast = music_state_service.norm_podcast
_fetch_feed_sync = podcast_service.fetch_feed
THUMB_MAX_BYTES = music_media_proxy.THUMB_MAX_BYTES
EPISODE_AUDIO_MAX_BYTES = music_media_proxy.EPISODE_AUDIO_MAX_BYTES
_THUMB_PLACEHOLDER = music_media_proxy.THUMB_PLACEHOLDER

logger = logging.getLogger("ethos-nas.routers.music")

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


# ── SSRF guard for client-supplied media URLs (stays in the router) ───
# ``/podcast-feed``, ``/episode-audio``, ``/chapters`` and ``/thumb`` make the
# server fetch a URL the client chose, so every target — including each redirect
# hop — must resolve to a public address. The white-box tests patch these names
# on this module (``M._validate_public_url``, ``M._open_public_media``), which
# is exactly why the guard did not move to a service.

EPISODE_AUDIO_TIMEOUT = 60
EPISODE_REDIRECTS = 4


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn a redirect into an HTTPError so the caller can validate the target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _validate_public_url(url: str, *, kind: str = "RSS") -> str:
    """Validate a user-supplied URL before the NAS fetches it.

    ``/podcast-feed?url=`` and ``/episode-audio?url=`` make the server perform
    an HTTP GET, so an authenticated client could otherwise probe the LAN or
    localhost (SSRF). Only http(s) URLs whose host resolves exclusively to
    public addresses pass.
    """
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail=f"Nieprawidłowy adres {kind}")

    parsed = urllib.parse.urlparse(raw)
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=422, detail=f"Adres {kind} bez nazwy hosta")
    try:
        infos = socket.getaddrinfo(
            host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as e:
        raise HTTPException(status_code=422, detail=f"Nie można rozwiązać hosta: {host}") from e

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            logger.warning("music: blocked non-public %s target %s (%s)", kind, host, ip)
            raise HTTPException(
                status_code=422,
                detail=f"{kind} nie może wskazywać adresu w sieci lokalnej",
            )
    return raw


def _validate_feed_url(url: str) -> str:
    """Backwards-compatible wrapper used by ``/podcast-feed``."""
    return _validate_public_url(url, kind="Feed")


def _open_public_media(url: str, range_spec: Optional[str], kind: str = "Adres odcinka") -> Any:
    """Open an external media URL, validating the host of every redirect hop.

    ``urllib``'s opener returns an ``addinfourl``/``HTTPResponse`` whose exact
    class varies with the handler chain, so the response is typed ``Any``. The
    callers only use ``.headers``, ``.read()``, ``.status`` and ``.close()``.
    """
    current = _validate_public_url(url, kind=kind)
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(EPISODE_REDIRECTS):
        headers = {"User-Agent": "Mozilla/5.0 (EthOS NAS media proxy)"}
        if range_spec:
            headers["Range"] = range_spec
        request = urllib.request.Request(current, headers=headers)
        try:
            return opener.open(request, timeout=EPISODE_AUDIO_TIMEOUT)
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                raise
            target = urllib.parse.urljoin(current, exc.headers.get("Location") or "")
            exc.close()
            if not target:
                raise HTTPException(status_code=502, detail="Przekierowanie bez adresu docelowego")
            current = _validate_public_url(target, kind=kind)
    raise HTTPException(status_code=502, detail=f"Zbyt wiele przekierowań ({kind.lower()})")


# ── Endpoints (thin — the logic lives in backend/services/) ────────────


@router.get("/resolve")
async def resolve(video_id: Optional[str] = Query(default=None), url: Optional[str] = Query(default=None)):
    """Metadata + direct stream URL for one video (debug / advanced clients)."""
    return await ytdlp_service.resolve_any(video_id, url)


@router.get("/stream")
async def stream(request: Request, video_id: str = Query(...)):
    """Proxy the audio stream with Range support (see music_media_proxy)."""
    return await music_media_proxy.stream_response(request, video_id)


@router.post("/download")
async def download(payload: MusicDownloadRequest):
    """Download a track to the NAS music folder (m4a when ffmpeg is present)."""
    return await ytdlp_service.download_any(payload.video_id, payload.url)


@router.post("/download-batch")
async def download_batch(payload: MusicBatchDownloadRequest):
    """Queue a bulk download (e.g. an entire playlist) into the NAS library."""
    return await ytdlp_service.start_batch(payload)


@router.get("/downloads/progress")
async def downloads_progress():
    """Status of the current (or last finished) batch download."""
    return ytdlp_service.progress()


@router.get("/library")
async def library(limit: int = Query(0, ge=0, le=5000), offset: int = Query(0, ge=0)):
    """Downloaded tracks (audio + sidecar metadata), newest first, paginated."""
    return await music_library.library_view(limit, offset)


@router.get("/library/optimize")
async def optimize_status():
    """Progress of the current (or last) library shrink job."""
    return music_optimize.snapshot()


@router.post("/library/optimize")
async def optimize_start(payload: MusicOptimizeRequest):
    """Re-encode every file above `threshold_mb` to a smaller AAC, in place."""
    return await music_optimize.start_validated(payload.threshold_mb, payload.bitrate)


@router.get("/library-file")
async def library_file(name: str = Query(...)):
    """Serve a downloaded file (Range-capable) for local playback."""
    return music_library.serve_library_file(name)


@router.delete("/library/{name}")
async def library_delete(name: str):
    """Remove a downloaded file (+ its metadata sidecar)."""
    return music_library.remove_library_file(name)


@router.get("/export/zip")
async def export_zip(request: Request, playlist_id: str = Query(...)):
    """Download one playlist as a ZIP (audio + playlist.m3u8 + README)."""
    path, name = await music_export.build_for_user(request, playlist_id)
    return FileResponse(
        path,
        filename=name,
        media_type="application/zip",
        background=BackgroundTask(music_export.cleanup_temp, path),
    )


@router.get("/radio/stations")
async def radio_stations(
    q: str = Query("", max_length=120),
    category: str = Query("", max_length=60),
):
    """Polish radio stations (live streams) with optional text/category filtering."""
    return await asyncio.to_thread(music_catalogs.stations_view, q, category)


@router.get("/podcasts/catalog")
async def podcast_catalog(
    q: str = Query("", max_length=120),
    category: str = Query("", max_length=60),
    sort: str = Query("popular", pattern="^(popular|name|recent)$"),
    limit: int = Query(0, ge=0, le=500),
    offset: int = Query(0, ge=0, le=5000),
):
    """Podcast discovery catalog (Polish shows), searchable and paginated."""
    return await asyncio.to_thread(music_catalogs.podcasts_view, q, category, sort, limit, offset)


@router.get("/config", response_model=MusicConfigResponse)
async def get_config():
    """Music app settings (download dir)."""
    return music_library.config_view()


@router.post("/device-state")
async def set_device_state(payload: MusicDeviceStateRequest):
    """Remember how many downloads the calling device holds."""
    return music_library.set_device_state(payload.count)


@router.post("/config")
async def set_config(payload: MusicConfigRequest):
    """Update music settings (only download_dir is user-configurable)."""
    return music_library.set_download_dir(payload.download_dir)


@router.get("/state", response_model=MusicLibraryState)
async def state_get(request: Request):
    """Full library state for the current user (web + Android share this)."""
    return await music_state_service.get_state(request)


@router.put("/state")
async def state_put(payload: StateImportRequest, request: Request):
    """Merge the client's state into the server document (server data wins)."""
    return await music_state_service.import_state(payload, request)


@router.get("/radio/state", response_model=RadioStateResponse)
async def radio_state_get(request: Request):
    """Favourite + recently played station ids for the current user."""
    return await music_state_service.radio_state_get(request)


@router.put("/radio/state")
async def radio_state_put(payload: RadioStateRequest, request: Request):
    """Replace the user's radio state (clients debounce and send the whole doc)."""
    return await music_state_service.radio_state_put(payload, request)


@router.post("/liked")
async def liked_add(payload: TrackEnvelope, request: Request):
    """Add a track to liked (idempotent — dedup by id|title)."""
    return await music_state_service.liked_add(payload, request)


@router.delete("/liked")
async def liked_remove(payload: TrackKeyRequest, request: Request):
    """Remove a track from liked (by id|title key), also from "Polubione"."""
    return await music_state_service.liked_remove(payload, request)


@router.get("/playlists/shared")
async def shared_playlist(owner: str = Query(...), id: str = Query(...)) -> dict:
    """Read-only view of another account's playlist (requires a grant)."""
    return music_playlists.shared_view(owner, id)


@router.post("/playlists")
async def playlist_create(payload: PlaylistCreateRequest, request: Request):
    """Create a playlist; the client may supply its own id (web + phone parity)."""
    return await music_playlists.create_playlist(payload, request)


@router.delete("/playlists/{pid}")
async def playlist_delete(pid: str, request: Request):
    """Delete a playlist by id."""
    return await music_playlists.delete_playlist(pid, request)


@router.put("/playlists/{pid}/tracks")
async def playlist_track_add(pid: str, payload: TrackEnvelope, request: Request):
    """Add a track to a playlist (idempotent — dedup by id|title)."""
    return await music_playlists.add_track(pid, payload, request)


@router.delete("/playlists/{pid}/tracks")
async def playlist_track_remove(pid: str, payload: TrackKeyRequest, request: Request):
    """Remove a track from a playlist (by id|title key)."""
    return await music_playlists.remove_track(pid, payload, request)


@router.patch("/playlists/{pid}/order")
async def playlist_reorder(pid: str, payload: PlaylistOrderRequest, request: Request):
    """Reorder a playlist's tracks (powering the phone's move up/down)."""
    return await music_playlists.reorder(pid, payload, request)


@router.patch("/playlists/{pid}")
async def playlist_rename(pid: str, payload: PlaylistRenameRequest, request: Request):
    """Rename a playlist („Polubione” keeps its fixed name)."""
    return await music_playlists.rename(pid, payload, request)


@router.post("/playlists/{pid}/import-m3u")
async def playlist_import_m3u(pid: str, payload: PlaylistM3uRequest, request: Request):
    """Import an M3U/M3U8 list into a playlist by matching the NAS library."""
    return await music_playlists.import_m3u(pid, payload, request)


@router.post("/history")
async def history_add(payload: TrackEnvelope, request: Request):
    """Record a played track (newest first, capped). Idempotent per key."""
    return await music_state_service.history_add(payload, request)


@router.post("/podcasts/subscribe")
async def podcast_subscribe(payload: PodcastSubscribeRequest, request: Request):
    """Add a podcast subscription (dedup by feed URL)."""
    return await music_state_service.podcast_subscribe(payload, request)


@router.delete("/podcasts/{pid}")
async def podcast_unsubscribe(pid: str, request: Request):
    """Remove a subscription (+ its cached episodes) by id."""
    return await music_state_service.podcast_unsubscribe(pid, request)


@router.put("/podcasts/{pid}/episodes")
async def podcast_episodes_save(pid: str, request: Request):
    """Store the latest fetched episodes for a subscription (replaces)."""
    return await music_state_service.podcast_episodes_save(pid, request)


@router.get("/search/suggest")
async def search_suggest(
    request: Request,
    q: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(8, ge=1, le=20),
):
    """Instant suggestions from local catalogs (no yt-dlp, safe to call per keystroke)."""
    return await music_unified.search_suggest(request, q, limit)


@router.get("/search")
async def search(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=500),
    type: str = Query(default="track", pattern="^(track|all)$"),
):
    """Flat YouTube search with local ranking; ``type=all`` spans every source."""
    return await music_unified.unified_search(q.strip(), limit, offset, type, request)


# ── Podcast feed proxy (RSS/Atom) ───────────────────────────────────
# Browsers would hit CORS on third-party feeds, so the web client asks the NAS
# to fetch + parse instead. The SSRF guard above validates the URL; the
# fetch/cache/artwork-relay lives in podcast_service.


@router.get("/podcast-feed")
async def podcast_feed(url: str, limit: int = 25):
    """Fetch + parse a public RSS/Atom feed (proxy for the web client).

    Auth-gated; results cached in memory for 10 minutes.
    """
    url = _validate_feed_url(url)
    return await podcast_service.feed_response(url, limit, _fetch_feed_sync)


# ── Media relays (episode audio / chapters / cover art) ──────────────
# The pipes live in music_media_proxy; the SSRF-guarded opener stays here and is
# passed in, so the tests' `M._open_public_media` patch keeps working.


@router.get("/episode-audio")
async def episode_audio(request: Request, url: str = Query(...)):
    """Relay a podcast enclosure so the PWA can store it for offline playback."""
    return await music_media_proxy.episode_audio_response(request, url, _open_public_media, EPISODE_AUDIO_MAX_BYTES)


@router.get("/chapters")
async def chapters(request: Request, url: str = Query(...)):
    """Fetch and normalise a `podcast:chapters` JSON document."""
    return await music_media_proxy.chapters_response(url, _open_public_media)


@router.get("/thumb")
async def thumb(url: str = Query(...)):
    """Relay a cover image so the PWA can store it next to the audio Blob."""
    return await music_media_proxy.thumb_response(url, _open_public_media, THUMB_MAX_BYTES)

@router.get("/replaygain/status")
async def replaygain_status():
    """Return count and stored ReplayGain values."""
    return music_replaygain.get_scan_summary()

@router.post("/replaygain/scan")
async def replaygain_scan():
    """Trigger a scan of the library for ReplayGain tags."""
    results = await music_replaygain.scan_library()
    return {"scanned": len(results), "tracks": results}
