"""Per-user login-session registry (ethos-nas#187).

The token-epoch mechanism (audit S8) is the *bulk* revocation layer: bumping a
user's epoch kills every token that account holds. This service adds the fine
layer on top — one record per minted JWT (its ``jti`` claim) with device and
last-seen metadata, so a user can see their active sessions in Settings and
revoke a single one without logging out everywhere.

Design rules:
  • Additive only — the epoch check in ``backend/main.py`` stays untouched; a
    request is rejected when *either* layer rejects it.
  • Bounded store (hard rule: no unbounded lists) — at most
    ``MAX_SESSIONS_PER_USER`` records per account; the oldest are pruned on
    every registration. Revoked records older than ``REVOKED_RETENTION_DAYS``
    are dropped at the same time.
  • Middleware-friendly reads — ``is_revoked``/``list_for_user`` sit behind a
    short signature cache (mtime + size), mirroring ``users_store.load_cached``
    because the auth middleware calls them for every request.
  • ``last_seen`` writes are throttled to one disk write per session per
    ``LAST_SEEN_WRITE_INTERVAL`` seconds; an unchanged file keeps its cache.

Store shape (``<DATA_DIR>/sessions.json``, version 1)::

    {"version": 1,
     "sessions": {"<jti>": {"id", "user", "user_id", "device", "ip",
                            "created_at", "last_seen", "revoked_at"}}}
"""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.session_service")

_STORE = json_store.get(settings.DATA_DIR / "sessions.json", dict, version=1)

#: Upper bound on *active* session records per account (store rule: no unbounded lists).
MAX_SESSIONS_PER_USER = 10
#: Drop revoked records older than this at registration time.
REVOKED_RETENTION_DAYS = 30
#: Throttle for ``last_seen`` disk writes, per session id.
LAST_SEEN_WRITE_INTERVAL = 60.0
#: Maximum length of a stored User-Agent string.
DEVICE_MAX_LEN = 160

_CACHE_LOCK = threading.Lock()
_CACHE: dict = {"signature": None, "at": 0.0, "sessions": {}}
_CACHE_TTL = 2.0

# jti → monotonic timestamp of the last ``last_seen`` write (throttle state).
_LAST_TOUCH: dict[str, float] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _signature():
    try:
        stat = _STORE.path().stat()
    except OSError:
        return None
    return (str(_STORE.path()), stat.st_mtime_ns, stat.st_size)


def _load_sessions() -> dict:
    """All session records behind a short signature cache (middleware path)."""
    signature = _signature()
    now = time.monotonic()
    with _CACHE_LOCK:
        if signature is not None and _CACHE["signature"] == signature and now - _CACHE["at"] < _CACHE_TTL:
            return dict(_CACHE["sessions"])

    data = _STORE.load()
    sessions = data.get("sessions") if isinstance(data, dict) else None
    sessions = dict(sessions) if isinstance(sessions, dict) else {}
    with _CACHE_LOCK:
        _CACHE.update(signature=_signature(), at=time.monotonic(), sessions=dict(sessions))
    return sessions


def _invalidate_cache() -> None:
    """Drop the read cache after a write (the signature check would catch it
    via mtime anyway; this makes revocation visible on the very next request
    even if the filesystem reports an unchanged signature)."""
    with _CACHE_LOCK:
        _CACHE.update(signature=None, at=0.0, sessions={})


def _sessions_of(data) -> dict:
    """The ``sessions`` mapping of a store document (defensive against shapes)."""
    sessions = data.get("sessions") if isinstance(data, dict) else None
    return dict(sessions) if isinstance(sessions, dict) else {}


def _public(entry: dict) -> dict:
    """Session metadata safe to expose — never any token material."""
    return {
        "id": entry.get("id"),
        "device": str(entry.get("device") or ""),
        "ip": str(entry.get("ip") or ""),
        "created_at": entry.get("created_at"),
        "last_seen": entry.get("last_seen"),
    }


def register(jti: str, user_id: str, username: str, device: str = "", ip: str = "") -> dict:
    """Record a freshly minted JWT as an active session and prune the account.

    Called from the login paths right after ``_create_token``. Pruning keeps at
    most ``MAX_SESSIONS_PER_USER`` records per user (oldest ``created_at``
    first, revoked records dropped regardless of age order) plus any revoked
    record older than ``REVOKED_RETENTION_DAYS``.
    """
    jti = str(jti or "")
    if not jti:
        raise ValueError("session id (jti) is required")
    now = _now()
    entry = {
        "id": jti,
        "user": str(username or ""),
        "user_id": str(user_id or ""),
        "device": str(device or "")[:DEVICE_MAX_LEN],
        "ip": str(ip or ""),
        "created_at": now,
        "last_seen": now,
        "revoked_at": None,
    }

    def _mutate(data) -> None:
        # ``json_store.update`` hands the whole document to the mutator; the
        # sessions mapping lives under its "sessions" key.
        sessions = _sessions_of(data)
        sessions[jti] = entry
        # Drop long-revoked records for everyone.
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(days=REVOKED_RETENTION_DAYS)).isoformat().replace("+00:00", "Z")
        )
        for sid in [
            s
            for s, e in sessions.items()
            if isinstance(e, dict) and e.get("revoked_at") and str(e.get("revoked_at")) < cutoff
        ]:
            sessions.pop(sid, None)
        # Bound the active records of this account.
        mine = sorted(
            (
                s
                for s, e in sessions.items()
                if isinstance(e, dict) and e.get("user") == entry["user"] and not e.get("revoked_at")
            ),
            key=lambda s: str(sessions[s].get("created_at") or ""),
        )
        for sid in mine[: max(0, len(mine) - MAX_SESSIONS_PER_USER)]:
            sessions.pop(sid, None)
        data["sessions"] = sessions

    _STORE.update(_mutate)
    _invalidate_cache()
    # Keep the throttle map bounded: forget ids no longer in the store.
    if len(_LAST_TOUCH) > 4 * MAX_SESSIONS_PER_USER:
        alive = set(_load_sessions())
        for sid in [s for s in _LAST_TOUCH if s not in alive]:
            _LAST_TOUCH.pop(sid, None)
    logger.info("Session %s… registered for %s", jti[:8], username)
    return entry


def list_for_user(username: str) -> list[dict]:
    """Active (non-revoked) sessions of *username*, most recently seen first."""
    username = str(username or "")
    items = [
        e
        for e in _load_sessions().values()
        if isinstance(e, dict) and e.get("user") == username and not e.get("revoked_at")
    ]
    items.sort(key=lambda e: str(e.get("last_seen") or ""), reverse=True)
    return [_public(e) for e in items]


def get(jti: str) -> Optional[dict]:
    """One session record (including revoked), or ``None``."""
    entry = _load_sessions().get(str(jti or ""))
    return dict(entry) if isinstance(entry, dict) else None


def is_revoked(jti: str) -> bool:
    """True when the session was explicitly revoked. Unknown jti → False.

    Tokens minted before this registry existed carry no ``jti`` at all and are
    never rejected here — the epoch layer still covers them.
    """
    entry = _load_sessions().get(str(jti or ""))
    return bool(isinstance(entry, dict) and entry.get("revoked_at"))


def touch(jti: str) -> None:
    """Update ``last_seen`` for an active session (throttled disk write).

    Called by the auth middleware on every authenticated request; unknown and
    revoked ids are ignored. At most one write per session per
    ``LAST_SEEN_WRITE_INTERVAL`` seconds.
    """
    jti = str(jti or "")
    if not jti:
        return
    now = time.monotonic()
    last = _LAST_TOUCH.get(jti)
    if last is not None and now - last < LAST_SEEN_WRITE_INTERVAL:
        return

    def _mutate(data) -> None:
        sessions = _sessions_of(data)
        entry = sessions.get(jti)
        if isinstance(entry, dict) and not entry.get("revoked_at"):
            entry["last_seen"] = _now()
        data["sessions"] = sessions

    _STORE.update(_mutate)
    _invalidate_cache()
    _LAST_TOUCH[jti] = now


def revoke(jti: str, username: str) -> bool:
    """Revoke one session; only its owner may do so.

    Returns ``True`` when the record existed and was revoked, ``False`` when
    the id is unknown or belongs to a different account (the router maps that
    to 404 — cross-user isolation).
    """
    jti = str(jti or "")
    username = str(username or "")

    def _mutate(data) -> None:
        sessions = _sessions_of(data)
        entry = sessions.get(jti)
        if not isinstance(entry, dict) or entry.get("user") != username or entry.get("revoked_at"):
            data["sessions"] = sessions
            return
        entry["revoked_at"] = _now()
        data["sessions"] = sessions

    before = get(jti)
    if not before or before.get("user") != username or before.get("revoked_at"):
        return False
    _STORE.update(_mutate)
    _invalidate_cache()
    _LAST_TOUCH.pop(jti, None)
    logger.info("Session %s… revoked for %s", jti[:8], username)
    return True


def revoke_all_for_user(username: str) -> int:
    """Revoke every active session of *username*; returns the count revoked."""
    username = str(username or "")
    targets = [
        e["id"]
        for e in _load_sessions().values()
        if isinstance(e, dict) and e.get("user") == username and not e.get("revoked_at")
    ]
    for jti in targets:
        revoke(jti, username)
    return len(targets)
