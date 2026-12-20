"""EthOS NAS — the per-user music library document (state sync store).

Extracted from ``routers/music.py`` (TODO.md P2-04): request/response models,
the per-account state document in ``<DATA_DIR>/users/<user>/music_library.json``,
track/podcast normalisation, the "Polubione" liked-playlist mirror and the
state/radio/liked/history/podcast-subscription operations. The router keeps
thin endpoints; both clients (the ``/music`` PWA and the old Android app) read
the same shapes.

One document per account is the single source of truth for liked tracks,
playlists, playback history and podcast subscriptions, shared by the web app
and Android.
"""

import asyncio
import copy
import hashlib
import logging
import re
import uuid
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from backend.services import user_data
from backend.services.music_catalogs import normalise_state_artwork, proxy_artwork

logger = logging.getLogger("ethos-nas.services.music_state_service")


# ── Request / response models (TODO.md P1-09) ────────────────────────────────
# Both clients (the `/music` PWA and the old Android app) send the wrapped
# `{"track": {...}}` form; the flat form is still accepted by `_norm_track`.


class MusicLibraryState(BaseModel):
    """Per-user library document returned by `GET /api/music/state`.

    Both clients read this shape (the `/music` PWA and the old Android app).
    Track dicts stay free-form on purpose — the normaliser in `_norm_track`
    evolves them without a migration — but the five top-level sections are a
    fixed contract, and unknown extra sections are preserved.
    """

    model_config = {"extra": "allow"}
    liked: List[dict] = Field(default_factory=list)
    playlists: List[dict] = Field(default_factory=list)
    history: List[dict] = Field(default_factory=list)
    podcasts: dict = Field(default_factory=dict)
    radio: dict = Field(default_factory=dict)


class TrackEnvelope(BaseModel):
    """A track in wrapped or flat form; fields are normalised by `_norm_track`.

    Unknown keys are allowed so a newer client can add metadata without a
    server release — the normaliser picks only the fields it knows.
    """

    model_config = {"extra": "allow"}
    track: Optional[dict] = None


class TrackKeyRequest(BaseModel):
    """Remove a track by its `id|title` key."""

    model_config = {"extra": "forbid"}
    key: str = Field(min_length=1, max_length=512)


class PlaylistOrderRequest(BaseModel):
    """New order of a playlist: `id|title` keys, first key plays first."""

    model_config = {"extra": "forbid"}
    keys: list[str] = Field(default_factory=list, max_length=2000)


class PlaylistRenameRequest(BaseModel):
    """New playlist name („Zmień nazwę" on the phone)."""

    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1, max_length=200)


class PlaylistM3uRequest(BaseModel):
    """Raw M3U/M3U8 text to import into a playlist (1 MiB cap)."""

    model_config = {"extra": "forbid"}
    content: str = Field(default="", max_length=1024 * 1024)


class PlaylistCreateRequest(BaseModel):
    """Create a playlist; the client may supply the id (web + phone parity)."""

    model_config = {"extra": "forbid"}
    name: str = Field(default="", max_length=200)
    id: str = Field(default="", max_length=64)


class StateImportRequest(BaseModel):
    """One-time import of phone-only state. Top-level shape only — the
    individual tracks/playlists are normalised item by item."""

    model_config = {"extra": "ignore"}
    liked: list[dict] = Field(default_factory=list, max_length=5000)
    playlists: list[dict] = Field(default_factory=list, max_length=500)
    history: list[dict] = Field(default_factory=list, max_length=2000)
    podcasts: dict = Field(default_factory=dict)


class PodcastSubscribeRequest(BaseModel):
    """`{"podcast": {...}}` (both clients) or a flat podcast object."""

    model_config = {"extra": "allow"}
    podcast: Optional[dict] = None


class RadioStateRequest(BaseModel):
    """Whole radio document (the PWA debounces and sends both lists)."""

    model_config = {"extra": "forbid"}
    favorites: list[str] = Field(default_factory=list, max_length=2000)
    recents: list[str] = Field(default_factory=list, max_length=2000)


class RadioStateResponse(BaseModel):
    favorites: list[str]
    recents: list[str]


# ── Library state (server-side sync) ────────────────────────────────

HISTORY_CAP = 50
_lib_lock = asyncio.Lock()


def library_store():
    """Per-user library document (no cross-account keys to leak)."""
    return user_data.user_store("music_library.json")


def empty_state() -> dict:
    return {
        "liked": [],
        "playlists": [],  # [{id, name, tracks: [track]}]
        "history": [],  # newest first, capped at HISTORY_CAP
        "podcasts": {"subscribed": [], "episodes": {}},  # podcast subs + fetched episodes
        "radio": {"favorites": [], "recents": []},  # radio station ids (web + Android)
    }


def load_states() -> dict:
    """The current user's state, wrapped in the legacy {uid: state} shape.

    Endpoints keep using the ``states[uid]`` pattern; the file itself now
    belongs to one account.
    """
    uid = user_data.current_username()
    data = library_store().load()
    return {uid: data} if isinstance(data, dict) else {}


def save_states(states: dict) -> None:
    uid = user_data.current_username()
    try:
        library_store().save(states.get(uid) or empty_state())
    except Exception as e:
        logger.error("music: cannot write the user library: %s", e)


def user_state(request) -> tuple[str, dict]:
    """(username, state-doc) for the authenticated user."""
    uid = user_data.current_username()
    data = library_store().load()
    st = data if isinstance(data, dict) else empty_state()
    # backfill missing sections (older docs)
    for k, v in empty_state().items():
        st.setdefault(k, copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
    return uid, st


def track_from_payload(payload: Any) -> dict:
    """Utwór z ciała requesta — akceptuje zarówno {"track": {...}}, jak i goły obiekt."""
    if isinstance(payload, dict):
        inner = payload.get("track")
        return inner if isinstance(inner, dict) else payload
    return {}


def norm_track(t: Any) -> Optional[dict]:
    """Normalize a track JSON to the shared shape used by both clients."""
    if not isinstance(t, dict):
        return None
    tid = str(t.get("id") or "").strip()
    title = str(t.get("title") or "").strip()
    if not tid and not title:
        return None
    return {
        "id": tid,
        "title": title,
        "artist": str(t.get("artist") or ""),
        "thumb": proxy_artwork(t.get("thumb") or t.get("thumbnail")),
        "dur": int(t.get("dur") or t.get("durationSec") or 0),
        "file_url": str(t.get("file_url") or t.get("fileUrl") or ""),
        "date": int(t.get("date") or t.get("dateEpochSec") or 0),
    }


def track_key(t: dict) -> str:
    return f"{t['id']}|{t['title']}"


def add_dedup(lst: list, track: dict) -> bool:
    """Append if not already present (by key). Returns True when added."""
    k = track_key(track)
    for existing in lst:
        if track_key(existing) == k:
            return False
    lst.append(track)
    return True


def remove_by_key(lst: list, key: str) -> bool:
    before = len(lst)
    lst[:] = [t for t in lst if track_key(t) != key]
    return len(lst) != before


# ── Liked = a normal playlist ("Polubione") ──────────────────────────
# The heart used to be a separate list, which the phone never downloaded
# (offline mirroring only walks playlists). "Liked" is now a real playlist
# with a fixed id, so every client sees one object and the phone keeps it on
# the device like any other playlist. The ``liked`` array survives as a
# compatibility view for the desktop app and the retired Android clients; the
# two are kept identical by the operations below.

LIKED_PLAYLIST_ID = "liked"
LIKED_PLAYLIST_NAME = "Polubione"


def liked_playlist(st: dict) -> dict:
    """Return (creating if needed) the playlist that backs the liked list."""
    playlists = st.setdefault("playlists", [])
    playlist = next((p for p in playlists if isinstance(p, dict) and str(p.get("id")) == LIKED_PLAYLIST_ID), None)
    if playlist is None:
        playlist = {"id": LIKED_PLAYLIST_ID, "name": LIKED_PLAYLIST_NAME, "tracks": []}
        playlists.insert(0, playlist)
    else:
        playlist["name"] = LIKED_PLAYLIST_NAME
    playlist.setdefault("tracks", [])
    return playlist


def liked_to_playlist(st: dict) -> bool:
    """Make the playlist mirror the liked list exactly (used on like/unlike)."""
    playlist = liked_playlist(st)
    tracks = [t for t in (st.get("liked") or []) if isinstance(t, dict)]
    if playlist["tracks"] != tracks:
        playlist["tracks"] = tracks
        return True
    return False


def playlist_to_liked(st: dict) -> bool:
    """Make the liked list mirror the playlist exactly (used on playlist edits)."""
    playlist = liked_playlist(st)
    tracks = [t for t in playlist.get("tracks") or [] if isinstance(t, dict)]
    if st.get("liked") != tracks:
        st["liked"] = tracks
        return True
    return False


def ensure_liked_playlist(st: dict) -> bool:
    """Create/repair "Polubione" without losing tracks on either side.

    Existing accounts have likes and no playlist; a client may also have added
    tracks to the playlist before the upgrade. Merge (union), then let the
    playlist be the single source of truth for the liked view.
    """
    playlist = liked_playlist(st)
    changed = False
    existing = {track_key(t) for t in playlist["tracks"] if isinstance(t, dict)}
    for track in st.get("liked") or []:
        if isinstance(track, dict) and track_key(track) not in existing:
            playlist["tracks"].append(track)
            existing.add(track_key(track))
            changed = True
    if playlist_to_liked(st):
        changed = True
    return changed


def norm_podcast(p: Any) -> Optional[dict]:
    if not isinstance(p, dict):
        return None
    rss = str(p.get("rss_url") or p.get("rssUrl") or "").strip()
    if not rss:
        return None
    # Id nadaje wyłącznie serwer (sha256 feeda) — klienci mogą wysyłać dowolny id,
    # bo to gwarantuje jedną tożsamość podcastu na web + Android.
    pid = hashlib.sha256(rss.encode()).hexdigest()[:16]
    return {
        "id": pid,
        "title": str(p.get("title") or "Podcast"),
        "desc": str(p.get("desc") or p.get("description") or ""),
        "rss_url": rss,
        "cover": proxy_artwork(p.get("cover") or p.get("coverUrl")),
    }


# ── Radio favourites (shared by web + Android) ────────────────────────
RADIO_FAVORITES_CAP = 500
RADIO_RECENTS_CAP = 8
_RADIO_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,40}$")


def clean_radio_ids(values: Any, cap: int) -> List[str]:
    """Validate station ids, de-duplicate, keep order and cap the list."""
    out: List[str] = []
    for value in values or []:
        sid = str(value or "").strip()
        if not sid or not _RADIO_ID_RE.match(sid) or sid in out:
            continue
        out.append(sid)
        if len(out) >= cap:
            break
    return out


# ── Operations (called by the thin router endpoints) ─────────────────


async def get_state(request) -> dict:
    """Full library state for the current user (web + Android share this).

    Also materialises the "Polubione" playlist for accounts whose likes still
    live only in the legacy ``liked`` list (one-time, idempotent write).
    """
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid)
        if not isinstance(cur, dict):
            cur = empty_state()
        for k, v in empty_state().items():
            cur.setdefault(k, copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
        if ensure_liked_playlist(cur):
            states[uid] = cur
            save_states(states)
    normalise_state_artwork(cur)
    return cur


async def import_state(payload: StateImportRequest, request) -> dict:
    """Merge the client's state into the server document. Server data wins per
    section — used for one-time import of data that previously lived only on the
    phone (library.json / podcasts.json). Safe when both Android stores import
    concurrently: each fills only what is still missing."""
    uid, _ = user_state(request)
    liked_in = [t for t in (norm_track(t) for t in payload.liked) if t]
    playlists_in = []
    for pl in payload.playlists:
        if not isinstance(pl, dict):
            continue
        pid = str(pl.get("id") or "") or uuid.uuid4().hex[:12]
        tracks = [norm_track(t) for t in (pl.get("tracks") or [])]
        playlists_in.append({"id": pid, "name": str(pl.get("name") or "Playlist"), "tracks": [t for t in tracks if t]})
    hist_in = [t for t in (norm_track(t) for t in payload.history) if t][:HISTORY_CAP]
    pc_in = payload.podcasts
    subs_in = [p for p in (norm_podcast(p) for p in ((pc_in or {}).get("subscribed") or [])) if p]
    episodes_in: dict = {}
    for pid, eps in ((pc_in or {}).get("episodes") or {}).items():
        norm = [t for t in (norm_track(t) for t in (eps or [])) if t]
        if norm:
            episodes_in[str(pid)] = norm

    async with _lib_lock:
        states = load_states()
        cur = states.get(uid)
        if not isinstance(cur, dict):
            cur = empty_state()
        for k, v in empty_state().items():
            cur.setdefault(k, copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
        if not cur["liked"]:
            cur["liked"] = liked_in
        if not cur["playlists"]:
            cur["playlists"] = playlists_in
        if not cur["history"]:
            cur["history"] = hist_in
        pc = cur["podcasts"]
        if not pc.get("subscribed"):
            pc["subscribed"] = subs_in
        eps_cur = pc.setdefault("episodes", {})
        for pid, eps in episodes_in.items():
            if not eps_cur.get(pid):
                eps_cur[pid] = eps
        ensure_liked_playlist(cur)
        states[uid] = cur
        save_states(states)
    return cur


async def radio_state_get(request) -> dict:
    """Favourite + recently played station ids for the current user."""
    _, state = user_state(request)
    raw_radio = state.get("radio")
    radio: Dict[str, Any] = raw_radio if isinstance(raw_radio, dict) else {}
    return {
        "favorites": clean_radio_ids(radio.get("favorites"), RADIO_FAVORITES_CAP),
        "recents": clean_radio_ids(radio.get("recents"), RADIO_RECENTS_CAP),
    }


async def radio_state_put(payload: RadioStateRequest, request) -> dict:
    """Replace the user's radio state (clients debounce and send the whole doc)."""
    uid, _ = user_state(request)
    radio = {
        "favorites": clean_radio_ids(payload.favorites, RADIO_FAVORITES_CAP),
        "recents": clean_radio_ids(payload.recents, RADIO_RECENTS_CAP),
    }
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        cur["radio"] = radio
        states[uid] = cur
        save_states(states)
    return radio


async def liked_add(payload: TrackEnvelope, request) -> dict:
    """Add a track to liked (idempotent — dedup by id|title).

    The "Polubione" playlist is updated in the same write, so the phone
    downloads the track like any other playlist entry.
    """
    track = norm_track(track_from_payload(payload.model_dump()))
    if not track:
        raise HTTPException(status_code=422, detail="Brak poprawnego utworu")
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        added = add_dedup(cur.setdefault("liked", []), track)
        changed = liked_to_playlist(cur)
        if added or changed:
            states[uid] = cur
            save_states(states)
    return {"added": added, "count": len(cur.get("liked") or [])}


async def liked_remove(payload: TrackKeyRequest, request) -> dict:
    """Remove a track from liked (by id|title key), also from "Polubione"."""
    key = payload.key
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        removed = remove_by_key(cur.setdefault("liked", []), key)
        changed = liked_to_playlist(cur)
        if removed or changed:
            states[uid] = cur
            save_states(states)
    return {"removed": removed, "count": len(cur.get("liked") or [])}


async def history_add(payload: TrackEnvelope, request) -> dict:
    """Record a played track (newest first, capped). Idempotent per key."""
    track = norm_track(track_from_payload(payload.model_dump()))
    if not track:
        raise HTTPException(status_code=422, detail="Brak poprawnego utworu")
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        hist = cur.setdefault("history", [])
        k = track_key(track)
        if not any(track_key(t) == k for t in hist):
            hist.insert(0, track)
            del hist[HISTORY_CAP:]
            states[uid] = cur
            save_states(states)
    return {"ok": True, "count": len(cur.get("history") or [])}


async def podcast_subscribe(payload: PodcastSubscribeRequest, request) -> dict:
    """Add a podcast subscription (dedup by feed URL)."""
    raw = payload.model_dump()
    inner = raw.get("podcast")
    pod = norm_podcast(inner if isinstance(inner, dict) else raw)
    if not pod:
        raise HTTPException(status_code=422, detail="Brak poprawnego podcastu")
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        subs = cur.setdefault("podcasts", {}).setdefault("subscribed", [])
        existing = next((s for s in subs if s.get("rss_url") == pod["rss_url"]), None)
        if existing is not None:
            # upsert — odśwież metadane (tytuł/okładka/opis) po pobraniu feeda
            existing["id"] = pod["id"]  # normalizacja tożsamości (sha256 feeda)
            for k in ("title", "desc", "cover"):
                if pod.get(k):
                    existing[k] = pod[k]
        else:
            subs.append(pod)
        states[uid] = cur
        save_states(states)
    return {"added": existing is None, "count": len(subs)}


async def podcast_unsubscribe(pid: str, request) -> dict:
    """Remove a subscription (+ its cached episodes) by id."""
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pc = cur.setdefault("podcasts", {})
        before = len(pc.setdefault("subscribed", []))
        pc["subscribed"] = [s for s in pc["subscribed"] if str(s.get("id")) != pid]
        removed = len(pc["subscribed"]) != before
        if removed:
            pc.get("episodes", {}).pop(pid, None)
            states[uid] = cur
            save_states(states)
    return {"removed": removed}


async def podcast_episodes_save(pid: str, request) -> dict:
    """Store the latest fetched episodes for a subscription (replaces)."""
    try:
        payload = await request.json()
    except Exception:
        payload = None
    eps_in = (
        payload
        if isinstance(payload, list)
        else ((payload or {}).get("episodes") or (payload or {}).get("tracks") or [])
    )
    norm = [t for t in (norm_track(t) for t in eps_in) if t]
    uid, st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pc = cur.setdefault("podcasts", {})
        subs = pc.setdefault("subscribed", [])
        if not any(str(s.get("id")) == pid for s in subs):
            raise HTTPException(status_code=404, detail="Subskrypcja nie istnieje")
        episodes = pc.setdefault("episodes", {})
        if norm:
            episodes[pid] = norm
        else:
            episodes.pop(pid, None)
        states[uid] = cur
        save_states(states)
    return {"ok": True, "count": len(norm)}
