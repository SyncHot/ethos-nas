"""EthOS NAS — Auto albums from ML facets (faces + geo + time).

Generates suggested auto-albums from Photos ML engine facets.
Albums are stored in the per-user albums.json with is_auto=True.
Rejection persistence is via auto_albums_rejects.json.
Periodic refresh is triggered on demand (e.g. after rescan).
"""

import asyncio
import json
import logging
import os
import secrets
import time
from typing import Dict, List, Optional, Set

from backend.services import gallery_albums, photos_ml_service, user_data
from backend.services.gallery_index import _index_state, _library

logger = logging.getLogger("ethos-nas.services.gallery_auto_albums")

AUTO_REJECTS_FILE = "auto_albums_rejects.json"
AUTO_META_FILE = "auto_albums_meta.json"


def _rejects_path(username: str) -> str:
    return str(user_data.user_path(AUTO_REJECTS_FILE, username))


def _meta_path(username: str) -> str:
    return str(user_data.user_path(AUTO_META_FILE, username))


def _load_rejects(username: str) -> Set[str]:
    p = _rejects_path(username)
    if not os.path.exists(p):
        return set()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return set(str(x) for x in data)
    except Exception as e:
        logger.debug("gallery_auto_albums: failed to load rejects for %s: %s", username, e)
    return set()


def _save_rejects(username: str, rejects: Set[str]) -> None:
    p = _rejects_path(username)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(sorted(rejects), f)


def _load_meta(username: str) -> Dict:
    p = _meta_path(username)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_meta(username: str, meta: Dict) -> None:
    p = _meta_path(username)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(meta, f)


def _visible_members(members: List[str]) -> List[str]:
    items = _index_state.get("items") or []
    private_paths = {it.get("path") for it in items if it.get("private")}
    out = []
    for p in members:
        if not p or p.endswith(".ethos.enc") or p in private_paths:
            continue
        try:
            from backend.services.path_scope import sanitize
            sanitize(p)
        except Exception:
            continue
        out.append(p)
    return out


async def generate_auto_albums(username: str) -> Dict:
    """Generate face-based auto albums for the user.

    Returns {"generated": int, "albums": [...]}.
    """
    rejects = _load_rejects(username)
    meta = _load_meta(username)

    try:
        clusters = await asyncio.to_thread(photos_ml_service.fetch_clusters)
    except Exception as exc:
        logger.error("Auto albums: engine unavailable %s", exc)
        return {"generated": 0, "albums": []}

    albums_store = _library(username).albums_store
    existing = albums_store.load() or []
    existing_ids = {a.get("id") for a in existing if a.get("id")}
    # filter auto albums
    auto_existing = [a for a in existing if a.get("is_auto")]

    generated = 0
    for cluster in clusters:
        cid = str(cluster.get("id"))
        if cid in rejects:
            continue
        members = _visible_members(cluster.get("members", []))
        if len(members) < 3:
            continue
        # name from engine persistence
        named = await asyncio.to_thread(photos_ml_service.load_named, username)
        match = photos_ml_service.match_name(members, named)
        name = (match or {}).get("name") or f"Auto: twarze #{cid}"
        # avoid duplicates
        if any(a.get("name") == name and a.get("is_auto") for a in auto_existing):
            continue
        album_id = secrets.token_hex(6)
        album = {
            "id": album_id,
            "name": name,
            "paths": sorted(members),
            "created": time.time(),
            "is_auto": True,
            "source": {"type": "faces", "cluster_id": cid},
        }
        existing.append(album)
        generated += 1

    # simple geo/time suggestions could be added here later
    if generated:
        albums_store.save(existing)
        meta["last_generated"] = time.time()
        _save_meta(username, meta)

    return {"generated": generated, "albums": [a for a in existing if a.get("is_auto")]}


async def list_auto_albums(username: str) -> Dict:
    albums_store = _library(username).albums_store
    existing = albums_store.load() or []
    auto = [a for a in existing if a.get("is_auto")]
    return {"albums": auto, "count": len(auto)}


async def reject_auto_album(username: str, album_id: str) -> Dict:
    albums_store = _library(username).albums_store
    existing = albums_store.load() or []
    new_list = [a for a in existing if a.get("id") != album_id]
    albums_store.save(new_list)
    # persist rejection source
    rejects = _load_rejects(username)
    # find source id
    for a in existing:
        if a.get("id") == album_id and a.get("source"):
            src = a.get("source")
            if src.get("type") == "faces":
                rejects.add(str(src.get("cluster_id")))
    _save_rejects(username, rejects)
    return {"ok": True, "removed": True}


async def refresh_auto_albums(username: str) -> Dict:
    return await generate_auto_albums(username)