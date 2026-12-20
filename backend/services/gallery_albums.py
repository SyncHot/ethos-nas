"""EthOS NAS — Gallery albums service (albums.json named path collections).

Extracted from `backend/routers/gallery.py` (#194, slice 3/3 of #22) so the
domain logic follows the repo rule "new logic lives in backend/services/" and
the router keeps only endpoints + thin delegation. Pure code move — API
responses are unchanged.

Shape: [{"id": "a1b2c3d4e5f6", "name": "Wedding", "paths": [abs paths], "created": epoch}]

What lives here:
- Store ops over the per-account albums.json (`_load_albums`, `_save_albums`,
  `find_album`, `albums_for`, `album_path_set[_for]`) under `ALBUMS_LOCK`.
- CRUD + listing logic for the /albums endpoints (own library and the
  read-only shared view via sharing_service grants).
- Public helpers consumed by other routers: `get_album` and
  `album_public_paths` (share-links router, #5). Private items and encrypted
  blobs are always excluded from public paths.
"""

import asyncio
import logging
import os
import secrets
import time
from typing import Optional

from fastapi import HTTPException

from backend.services import sharing_service, user_data
from backend.services.gallery_index import _index_state, _library
from backend.services.gallery_private import ENC_SUFFIX

logger = logging.getLogger("ethos-nas.services.gallery_albums")

ALBUMS_LOCK = asyncio.Lock()


def _load_albums() -> list:
    data = _library().albums_store.load()
    return [a for a in data if isinstance(a, dict) and a.get("id")] if isinstance(data, list) else []


def _save_albums(albums: list) -> None:
    _library().albums_store.save(albums)


def find_album(album_id: str) -> Optional[dict]:
    for a in _load_albums():
        if a.get("id") == album_id:
            return a
    return None


# Backwards-compatible private alias (tests/anchors used _find_album).
_find_album = find_album


def album_path_set(album_id: str) -> set:
    a = find_album(album_id)
    return {p for p in (a or {}).get("paths", []) if isinstance(p, str)}


def albums_for(username: str) -> list:
    """Albums from an explicit account's store (read-only sharing view)."""
    data = _library(username).albums_store.load()
    return [a for a in data if isinstance(a, dict) and a.get("id")] if isinstance(data, list) else []


def album_path_set_for(username: str, album_id: str) -> set:
    for album in albums_for(username):
        if album.get("id") == album_id:
            return {p for p in (album.get("paths") or []) if isinstance(p, str)}
    return set()


def get_album(album_id: str) -> Optional[dict]:
    """The caller's album by id — public helper for the share-links router."""
    return find_album(album_id)


def album_public_paths(username: str, album_id: str) -> list[str]:
    """Public file paths of one account's Photos album.

    Private items and encrypted blobs are always excluded, and only indexed
    paths are served (a path that left the index — deleted or made private —
    never passes). Returns [] when the album does not exist. Public helper
    consumed by the share-links router for tokenised album URLs (#5).
    """
    name = user_data.safe_username(username)
    lib = _library(name)
    album = next((a for a in albums_for(name) if a.get("id") == album_id), None)
    if album is None:
        return []
    indexed = {it["path"]: it for it in (lib.state["items"] or [])}
    out: list[str] = []
    seen: set[str] = set()
    for p in album.get("paths", []):
        if not isinstance(p, str):
            continue
        ap = os.path.abspath(os.path.expanduser(p))
        if ap in seen:
            continue
        it = indexed.get(ap)
        if it is None or it.get("private") or str(it.get("path") or "").endswith(ENC_SUFFIX):
            continue
        seen.add(ap)
        out.append(ap)
    return out


def _album_summary(album: dict, indexed: set, **extra) -> dict:
    paths = [p for p in album.get("paths", []) if isinstance(p, str)]
    return {
        "id": album["id"],
        "name": album.get("name", ""),
        "count": sum(1 for p in paths if p in indexed),
        "created": float(album.get("created") or 0),
        **extra,
    }


def list_albums(caller: str, owner: str = "") -> dict:
    """Album list with live counts (GET /albums logic).

    `owner` switches to a read-only shared view: only albums explicitly granted
    to the caller by that account are returned, each tagged `shared: true`.
    """
    if owner and owner != caller:
        grants = [
            g for g in sharing_service.list_incoming(caller) if g.get("kind") == "album" and g.get("owner") == owner
        ]
        if not grants:
            raise HTTPException(status_code=403, detail="No albums shared by this user")
        granted = {str(g.get("resource") or "") for g in grants}
        indexed = {
            it["path"]
            for it in (_library(owner).state["items"] or [])
            if not it.get("private") and not str(it.get("path") or "").endswith(ENC_SUFFIX)
        }
        out = []
        for album in albums_for(owner):
            if album["id"] not in granted:
                continue
            out.append(_album_summary(album, indexed, owner=owner, shared=True))
        return {"albums": out, "owner": owner}

    indexed = {it["path"] for it in (_index_state["items"] or [])}
    return {"albums": [_album_summary(a, indexed) for a in _load_albums()]}


async def create_album(name: str) -> dict:
    """Create an album (POST /albums logic); 409 on a duplicate name."""
    name = (name or "").strip()[:80]
    if not name:
        raise HTTPException(status_code=400, detail="name required")
    async with ALBUMS_LOCK:
        albums = _load_albums()
        if any((a.get("name") or "").lower() == name.lower() for a in albums):
            raise HTTPException(status_code=409, detail="an album with this name exists")
        album = {"id": secrets.token_hex(6), "name": name, "paths": [], "created": time.time()}
        albums.append(album)
        _save_albums(albums)
    return {"ok": True, "album": {"id": album["id"], "name": album["name"], "count": 0, "created": album["created"]}}


async def delete_album(album_id: str) -> dict:
    """Delete an album (DELETE /albums/{id} logic); 404 when unknown."""
    async with ALBUMS_LOCK:
        albums = _load_albums()
        kept = [a for a in albums if a.get("id") != album_id]
        if len(kept) == len(albums):
            raise HTTPException(status_code=404, detail="unknown album")
        _save_albums(kept)
    return {"ok": True}


async def add_paths(album_id: str, paths: list) -> dict:
    """Add items to an album (POST /albums/{id}/add logic).

    Only indexed paths are accepted; the rest come back in `failed` so the UI
    can retry after a rescan.
    """
    async with ALBUMS_LOCK:
        albums = _load_albums()
        album = next((a for a in albums if a.get("id") == album_id), None)
        if album is None:
            raise HTTPException(status_code=404, detail="unknown album")
        indexed = {it["path"] for it in (_index_state["items"] or [])}
        have = set(album.get("paths", []))
        added = 0
        failed: list[str] = []
        for p in paths[:500]:
            if not isinstance(p, str) or not p:
                continue
            ap = os.path.abspath(os.path.expanduser(p))
            if ap not in indexed:
                failed.append(ap)
                continue
            if ap not in have:
                have.add(ap)
                added += 1
        album["paths"] = sorted(have)
        _save_albums(albums)
    return {"ok": True, "added": added, "failed": failed}


async def remove_paths(album_id: str, paths: list) -> dict:
    """Remove items from an album (POST /albums/{id}/remove logic)."""
    async with ALBUMS_LOCK:
        albums = _load_albums()
        album = next((a for a in albums if a.get("id") == album_id), None)
        if album is None:
            raise HTTPException(status_code=404, detail="unknown album")
        drop = {os.path.abspath(os.path.expanduser(p)) for p in paths[:500] if isinstance(p, str) and p}
        before = len(album.get("paths", []))
        album["paths"] = [p for p in album.get("paths", []) if p not in drop]
        _save_albums(albums)
    return {"ok": True, "removed": before - len(album["paths"])}
