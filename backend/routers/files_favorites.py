"""EthOS NAS — Files Favorites Router (HTTP endpoints)

REST:
- GET /api/files/favorites  — list starred folders for the current user
- PUT /api/files/favorites  — star or unstar a folder

Split from routers/files.py (#203, parent #23). Behavior is identical to the
former in-file implementation: per-user storage via json_store, dead links
pruned on read, favorites on offline removable media kept as ``exists: false``.
"""

import logging
import os

from fastapi import APIRouter, Depends, Request

from backend.config import settings
from backend.models import FavoriteRequest
from backend.services import json_store, path_scope

logger = logging.getLogger("ethos-nas.routers.files_favorites")

# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06).
_scope_request = path_scope.scope_request

router = APIRouter(dependencies=[Depends(_scope_request)])

FAVORITES_FILE = settings.DATA_DIR / "favorites.json"


# ── Favorites (starred locations, per user) ──────────────────────────────────

_FAVORITES_STORE = json_store.get(FAVORITES_FILE)  # {username: [path, ...]}


def _load_favorites() -> dict:
    data = _FAVORITES_STORE.load()  # quarantines a corrupt file and logs it
    return data if isinstance(data, dict) else {}


def _save_favorites(data: dict):
    _FAVORITES_STORE.save(data)


def _current_username(request: Request) -> str:
    payload = getattr(request.state, "current_user", None) or {}
    return payload.get("username") or "default"


def _favorite_on_unmounted_media(path: str) -> bool:
    """True when a *missing* favorite sits on removable media that is offline.

    A folder under /mnt or /media is not a dead link while its volume is
    unplugged: the entry is kept and reported ``exists: false``. Once the
    volume is mounted again, a missing folder underneath it has really been
    deleted and gets pruned with the rest.
    """
    if not any(path == root or path.startswith(root + "/") for root in ("/mnt", "/media")):
        return False
    probe = os.path.dirname(path)
    while probe and probe != "/":
        if os.path.exists(probe):
            return not os.path.ismount(probe)
        probe = os.path.dirname(probe)
    return True


def _prune_missing_favorites(data: dict, user: str) -> list[str]:
    """Drop starred folders that no longer exist (offline volumes are kept)."""
    if not isinstance(data, dict):
        return []
    paths = [p for p in (data.get(user) or []) if isinstance(p, str)]
    kept = [p for p in paths if os.path.isdir(p) or _favorite_on_unmounted_media(p)]
    dropped = len(paths) - len(kept)
    if dropped:
        logger.info("Pruned %d missing favorite(s) for %s", dropped, user)
        data[user] = kept
    return kept


@router.get("/favorites")
async def list_favorites(request: Request) -> dict:
    """List starred folders for the current user (dead links are pruned)."""
    user = _current_username(request)
    paths = [p for p in (_load_favorites().get(user) or []) if isinstance(p, str)]
    # Stale entries accumulate when folders are deleted outside the UI (another
    # app, SSH, a removed share), so reconcile on read — a cheap isdir() per
    # star — instead of showing phantom folders in the sidebar forever.
    if any(not os.path.isdir(p) and not _favorite_on_unmounted_media(p) for p in paths):
        paths = _FAVORITES_STORE.update(lambda data: _prune_missing_favorites(data, user))
    favorites = [{"path": p, "name": os.path.basename(p.rstrip("/")) or p, "exists": os.path.isdir(p)} for p in paths]
    return {"favorites": favorites, "total": len(favorites)}


@router.put("/favorites")
async def set_favorite(body: FavoriteRequest, request: Request) -> dict:
    """Star or unstar a folder."""
    abs_path = path_scope.sanitize(body.path)
    user = _current_username(request)

    def _mutate(data: dict) -> list[str]:
        # Atomic read-modify-write: two clicks in different windows must not
        # clobber each other's star (TODO.md P2-11).
        if not isinstance(data, dict):
            data.clear()
        paths = [p for p in (data.get(user) or []) if isinstance(p, str)]
        if body.starred and abs_path not in paths:
            paths.append(abs_path)
        elif not body.starred:
            paths = [p for p in paths if p != abs_path]
        data[user] = paths
        return paths

    paths = _FAVORITES_STORE.update(_mutate)
    return {"ok": True, "favorites": paths}
