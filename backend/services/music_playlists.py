"""EthOS NAS — playlist management for the music library (per-user JSON store).

Extracted from ``routers/music.py`` (TODO.md P2-04): create/delete/rename,
add/remove/reorder tracks, M3U import and the public shared-playlist view.
"Polubione" (id ``liked``) is a normal playlist — edits to it mirror back into
the legacy ``liked`` array via ``music_state_service.playlist_to_liked`` so
both clients (web PWA + Android) stay in sync.
"""

import asyncio
import logging
import urllib.parse
import uuid
from typing import List

from fastapi import HTTPException

from backend.services import music_library
from backend.services import sharing_resources
from backend.services import sharing_service
from backend.services import user_data
from backend.services.music_state_service import (
    LIKED_PLAYLIST_ID,
    LIKED_PLAYLIST_NAME,
    PlaylistCreateRequest,
    PlaylistM3uRequest,
    PlaylistOrderRequest,
    PlaylistRenameRequest,
    TrackEnvelope,
    TrackKeyRequest,
    _lib_lock,
    add_dedup,
    empty_state,
    ensure_liked_playlist,
    liked_playlist,
    load_states,
    norm_track,
    playlist_to_liked,
    remove_by_key,
    save_states,
    track_from_payload,
    track_key,
    user_state,
)

logger = logging.getLogger("ethos-nas.services.music_playlists")


def parse_m3u(content: str) -> List[str]:
    """Track names from an M3U/M3U8 document (directives and blanks dropped)."""
    out: List[str] = []
    for raw in (content or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name = line.replace("\\", "/").split("/")[-1].strip()
        if name:
            out.append(name)
    return out


async def create_playlist(payload: PlaylistCreateRequest, request) -> dict:
    """Create a playlist. Body: {name, id?}. The client may supply its own id so the
    same playlist keeps one identity across web + Android; a server id is generated
    when omitted or when the supplied id already exists."""
    name = payload.name.strip() or "Nowa playlista"
    wanted_id = payload.id.strip()
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        # "Polubione" is one fixed playlist; asking for it again returns it
        # instead of creating a second playlist with the same name.
        if name.casefold() == LIKED_PLAYLIST_NAME.casefold():
            existing = liked_playlist(cur)
            if ensure_liked_playlist(cur):
                states[uid] = cur
                save_states(states)
            return existing
        pls = cur.setdefault("playlists", [])
        existing_ids = {str(p.get("id")) for p in pls}
        pid = wanted_id if (wanted_id and wanted_id not in existing_ids) else uuid.uuid4().hex[:12]
        pl = {"id": pid, "name": name, "tracks": []}
        pls.append(pl)
        states[uid] = cur
        save_states(states)
    return pl


async def delete_playlist(pid: str, request) -> dict:
    """Delete a playlist by id.

    Deleting "Polubione" clears the liked list too — it is one object, not a
    special case the user cannot get rid of.
    """
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        before = len(cur.setdefault("playlists", []))
        cur["playlists"] = [p for p in cur["playlists"] if str(p.get("id")) != pid]
        deleted = len(cur["playlists"]) != before
        cleared = False
        if deleted and pid == LIKED_PLAYLIST_ID:
            cleared = bool(cur.get("liked"))
            cur["liked"] = []
        if deleted or cleared:
            states[uid] = cur
            save_states(states)
    return {"deleted": deleted}


async def add_track(pid: str, payload: TrackEnvelope, request) -> dict:
    """Add a track to a playlist (idempotent — dedup by id|title)."""
    track = norm_track(track_from_payload(payload.model_dump()))
    if not track:
        raise HTTPException(status_code=422, detail="Brak poprawnego utworu")
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pl = next((p for p in cur.setdefault("playlists", []) if str(p.get("id")) == pid), None)
        if not pl:
            raise HTTPException(status_code=404, detail="Playlista nie istnieje")
        added = add_dedup(pl.setdefault("tracks", []), track)
        synced = playlist_to_liked(cur) if pid == LIKED_PLAYLIST_ID else False
        if added or synced:
            states[uid] = cur
            save_states(states)
    return {"added": added, "count": len(pl.get("tracks") or [])}


async def remove_track(pid: str, payload: TrackKeyRequest, request) -> dict:
    """Remove a track from a playlist (by id|title key)."""
    key = payload.key
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pl = next((p for p in cur.setdefault("playlists", []) if str(p.get("id")) == pid), None)
        if not pl:
            raise HTTPException(status_code=404, detail="Playlista nie istnieje")
        removed = remove_by_key(pl.setdefault("tracks", []), key)
        synced = playlist_to_liked(cur) if pid == LIKED_PLAYLIST_ID else False
        if removed or synced:
            states[uid] = cur
            save_states(states)
    return {"removed": removed, "count": len(pl.get("tracks") or [])}


async def reorder(pid: str, payload: PlaylistOrderRequest, request) -> dict:
    """Reorder a playlist's tracks (powering the phone's move up/down).

    Keys are `id|title` (the same identity the other playlist endpoints use).
    Unknown keys are ignored and tracks the client did not mention keep their
    relative order at the end — a stale client must never lose tracks.
    """
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pl = next((p for p in cur.setdefault("playlists", []) if str(p.get("id")) == pid), None)
        if not pl:
            raise HTTPException(status_code=404, detail="Playlista nie istnieje")
        tracks = [t for t in pl.setdefault("tracks", []) if isinstance(t, dict)]
        by_key = {track_key(track): track for track in tracks}
        ordered = [by_key.pop(key) for key in payload.keys if key in by_key]
        ordered.extend(track for track in tracks if track_key(track) in by_key)
        changed = ordered != tracks
        if changed:
            pl["tracks"] = ordered
            if pid == LIKED_PLAYLIST_ID:
                playlist_to_liked(cur)
            states[uid] = cur
            save_states(states)
    return {"changed": changed, "count": len(ordered), "playlist": pl}


async def rename(pid: str, payload: PlaylistRenameRequest, request) -> dict:
    """Rename a playlist („Polubione” keeps its fixed name)."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Nazwa nie może być pusta")
    if pid == LIKED_PLAYLIST_ID and name.casefold() != LIKED_PLAYLIST_NAME.casefold():
        raise HTTPException(status_code=409, detail=f"Ta playlista zawsze nazywa się „{LIKED_PLAYLIST_NAME}”")
    uid, _st = user_state(request)
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pl = next((p for p in cur.setdefault("playlists", []) if str(p.get("id")) == pid), None)
        if not pl:
            raise HTTPException(status_code=404, detail="Playlista nie istnieje")
        pl["name"] = name
        states[uid] = cur
        save_states(states)
    return {"ok": True, "playlist": pl}


async def import_m3u(pid: str, payload: PlaylistM3uRequest, request) -> dict:
    """Import an M3U/M3U8 list into a playlist by matching the NAS library.

    Entries match by file name, then by title (case-insensitive); whatever is
    not in the library is reported instead of failing the whole import.
    """
    entries = parse_m3u(payload.content)
    if not entries:
        raise HTTPException(status_code=422, detail="Brak wpisów w tej liście M3U")
    items = await asyncio.to_thread(music_library.library_items_cached)
    by_name = {str(item.get("name") or "").casefold(): item for item in items}
    by_title = {str(item.get("title") or "").strip().casefold(): item for item in items}

    uid, _st = user_state(request)
    matched: List[str] = []
    unmatched: List[str] = []
    added = 0
    async with _lib_lock:
        states = load_states()
        cur = states.get(uid) or empty_state()
        pl = next((p for p in cur.setdefault("playlists", []) if str(p.get("id")) == pid), None)
        if not pl:
            raise HTTPException(status_code=404, detail="Playlista nie istnieje")
        for entry in entries:
            item = by_name.get(entry.casefold()) or by_title.get(entry.casefold())
            if not item:
                unmatched.append(entry)
                continue
            track = norm_track(
                {
                    "id": item.get("video_id") or item.get("name"),
                    "title": item.get("title") or item.get("name"),
                    "artist": item.get("artist") or "",
                    "thumb": item.get("thumbnail") or "",
                    "dur": item.get("duration") or 0,
                    "file_url": item.get("url") or "",
                }
            )
            if not track:
                unmatched.append(entry)
                continue
            if add_dedup(pl.setdefault("tracks", []), track):
                added += 1
                matched.append(track["title"])
            else:
                matched.append(f"{track['title']} (już jest)")
        if pid == LIKED_PLAYLIST_ID:
            playlist_to_liked(cur)
        if added:
            states[uid] = cur
            save_states(states)
    return {
        "added": added,
        "matched": matched[:200],
        "unmatched": unmatched[:200],
        "count": len(pl.get("tracks") or []),
    }


def shared_view(owner: str, id: str) -> dict:
    """Read-only view of another account's playlist (requires a grant).

    Local tracks are rewritten to ``/api/files/raw?path=…`` so the recipient
    streams them through the normal read scope; remote/engine tracks keep their
    existing URL. Playlist mutation endpoints stay owner-only.
    """
    caller = user_data.current_username()
    if not owner or owner == caller:
        raise HTTPException(status_code=400, detail="Owner must be another user")
    if not sharing_service.allows_resource(caller, owner, "playlist", id):
        raise HTTPException(status_code=404, detail="Playlist not found")
    state = user_data.user_store("music_library.json", dict, username=owner).load()
    playlist = next(
        (p for p in (state.get("playlists") or []) if isinstance(p, dict) and str(p.get("id") or "") == id), None
    )
    if playlist is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    allowed_paths = sharing_resources.shareable_paths(owner, "playlist", id)
    tracks = []
    for raw in playlist.get("tracks") or []:
        if not isinstance(raw, dict):
            continue
        track = dict(raw)
        local = sharing_resources.local_track_path(owner, track.get("file_url") or "")
        if local:
            if local not in allowed_paths:
                continue  # not shareable (e.g. path outside the owner's scope)
            track["file_url"] = "/api/files/raw?path=" + urllib.parse.quote(local)
            track["shared_local"] = True
        tracks.append(track)
    return {
        "id": id,
        "name": str(playlist.get("name") or ""),
        "owner": owner,
        "tracks": tracks,
        "count": len(tracks),
    }
