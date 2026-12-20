"""EthOS NAS — editor recent-projects store + path expansion (P2-06b, #208).

The recents list is per-user JSON under ``DATA_DIR`` (``editor.json``) capped
at MAX_RECENTS entries; the router keeps the HTTP surface (models, endpoints,
error mapping) and delegates every store mutation here. Extracted from
``routers/editor.py`` so the router stays a thin wiring layer (#208 AC:
editor.py < 400 lines).
"""

import logging
import os
import pwd
import threading
from datetime import UTC, datetime

from backend.services import path_scope, user_data

logger = logging.getLogger("ethos-nas.services.editor_projects_service")

MAX_RECENTS = 12

_LOCK = threading.Lock()


def _load_recents() -> list[dict]:
    data = user_data.user_store("editor.json", version=1).load()
    recents = data.get("recents", []) if isinstance(data, dict) else []
    return [r for r in recents if isinstance(r, dict) and r.get("path")]


def _save_recents(recents: list[dict]) -> None:
    user_data.user_store("editor.json", version=1).save({"version": 1, "recents": recents})


def list_recents() -> list[dict]:
    with _LOCK:
        return _load_recents()


def remove_recent(path: str) -> list[dict]:
    with _LOCK:
        recents = [r for r in _load_recents() if r["path"] != path]
        _save_recents(recents)
        return recents


def add_recent(path: str) -> list[dict]:
    """De-duplicate *path*, insert it at the top and cap the list; returns it."""
    with _LOCK:
        recents = [r for r in _load_recents() if r["path"] != path]
        recents.insert(
            0,
            {
                "path": path,
                "name": os.path.basename(path.rstrip("/")) or "/",
                "opened_at": datetime.now(UTC).isoformat(),
            },
        )
        recents = recents[:MAX_RECENTS]
        _save_recents(recents)
        return recents


def expand_request_path(request, path: str) -> str:
    """Expand a leading ``~`` against the *requesting* user's home directory.

    The service runs as the ``ethos-nas`` account, so ``os.path.expanduser``
    alone would resolve ``~/…`` against the service account's HOME (e.g.
    ``~/apps/…`` → ``/home/apps/…``) instead of the browser user's home.
    The JWT payload (attached by the auth middleware) carries the username —
    use its passwd entry. ``~user/…`` forms and unknown users fall back to
    plain ``expanduser``. The result always passes through ``path_scope``.
    """
    if path == "~" or path.startswith("~/"):
        username = (getattr(request.state, "current_user", None) or {}).get("username")
        if username:
            try:
                path = pwd.getpwnam(username).pw_dir + path[1:]
            except KeyError:
                logger.warning("cannot resolve home for user %r; falling back to service HOME", username)
        else:
            logger.warning("no username in request state; falling back to service HOME for %r", path)
    return path_scope.sanitize(path)
