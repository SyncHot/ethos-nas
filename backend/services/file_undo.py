"""EthOS NAS — Undo stack for File Manager move/rename operations (#45).

The Trash already covers *delete*; this store covers the two destructive-ish
operations that were not reversible from the UI: **move** (cut → paste) and
**rename**. Every successful operation records one entry per user; the UI can
pop the newest entry and reverse it.

Storage: ``<DATA_DIR>/file_undo.json`` via :mod:`services/json_store` —
``{username: [entry, ...]}``, newest first, capped at ``MAX_ENTRIES_PER_USER``
so the store never grows without bound (hard-rules: no unbounded lists).

An entry looks like::

    {"id": "<hex>", "kind": "move"|"rename",
     "items": [{"src": "/abs/old", "dst": "/abs/new"}, ...],
     "created": 1734800000.0}

``src`` is where the item lived **before** the operation, ``dst`` where it
landed — undoing means moving every item back from ``dst`` to ``src``.
"""

import logging
import time
import uuid

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.file_undo")

UNDO_FILE = settings.DATA_DIR / "file_undo.json"
MAX_ENTRIES_PER_USER = 5

_store = json_store.get(UNDO_FILE, dict, version=1)


def record_undo(username: str, kind: str, items: list[dict]) -> None:
    """Push one undo entry (newest first) for *username*; cap the stack.

    *items* is a list of ``{"src": ..., "dst": ...}`` absolute paths — the
    reverse direction of what the operation just did. Must never raise: the
    callers are success paths of file operations and a broken undo record may
    not fail the operation that succeeded.
    """
    if not username or not items:
        return
    try:
        entry = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "items": [{"src": str(i.get("src", "")), "dst": str(i.get("dst", ""))} for i in items],
            "created": time.time(),
        }

        def _push(data):
            stack = list(data.get(username) or [])
            stack.insert(0, entry)
            data[username] = stack[:MAX_ENTRIES_PER_USER]

        _store.update(_push)
    except Exception:  # noqa: BLE001 — undo recording must not break the op
        logger.error("Could not record undo entry for %s", username, exc_info=True)


def latest_undo(username: str) -> dict | None:
    """Newest undo entry for *username* (or None). Read-only."""
    if not username:
        return None
    try:
        data = _store.load()
        stack = data.get(username) or []
        return stack[0] if stack else None
    except Exception:  # noqa: BLE001
        logger.error("Could not read undo store for %s", username, exc_info=True)
        return None


def pop_undo(username: str) -> dict | None:
    """Remove and return the newest undo entry for *username* (or None)."""
    if not username:
        return None
    try:

        def _pop(data):
            stack = list(data.get(username) or [])
            if not stack:
                return None
            entry = stack.pop(0)
            data[username] = stack
            return entry

        return _store.update(_pop)
    except Exception:  # noqa: BLE001
        logger.error("Could not pop undo entry for %s", username, exc_info=True)
        return None
