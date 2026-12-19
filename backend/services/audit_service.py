"""EthOS NAS — unified audit trail (security events).

One bounded, versioned store that answers "who deleted / changed / accessed
what and when". Distinct from the diagnostic log store (``log_service``,
docs/logs.md): audit events are a security record for admins, not debug
output, so they live in their own json_store file with an explicit cap.

Rules:
- ``record()`` / ``record_batch()`` never raise — auditing must not break the
  operation it records (same contract as ``notifications_service.emit_event``).
- The store is capped at ``MAX_EVENTS`` (trimmed on every write) and swept by
  age (``RETENTION_DAYS``) at startup — no unbounded lists (AGENTS.md Stores).
- Never record credentials, tokens or request bodies with passwords.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.audit_service")

DATA_FILE = settings.DATA_DIR / "audit.json"
SCHEMA_VERSION = 1

# Hard cap — the oldest events are trimmed on every write. Age-based cleanup
# runs in ``sweep()`` (called once at startup from main.py's lifespan).
MAX_EVENTS = 5000
RETENTION_DAYS = 90


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "events": []}


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError("audit store is not an object with an events list")
    data["events"] = [e for e in data["events"] if isinstance(e, dict) and e.get("id")]
    return data


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=_migrate)


def _event(action: str, *, user: str = "", target: str = "", detail: str = "", ip: str = "") -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "ts": _now_iso(),
        "user": str(user)[:64],
        "action": str(action)[:64],
        "target": str(target)[:512],
        "detail": str(detail)[:512],
        "ip": str(ip)[:64],
    }


def _append(events: list[dict]) -> None:
    """Append events and trim to the cap. Never raises."""
    if not events:
        return
    try:

        def _mutate(store: dict) -> int:
            items = store.setdefault("events", [])
            items.extend(events)
            overflow = len(items) - MAX_EVENTS
            if overflow > 0:
                del items[:overflow]
            return len(items)

        _STORE.update(_mutate)
    except Exception:  # noqa: BLE001 — auditing must never break the caller
        logger.error("Could not persist audit events (%d)", len(events), exc_info=True)


def record(action: str, *, user: str = "", target: str = "", detail: str = "", ip: str = "") -> None:
    """Record one audit event (e.g. ``login``, ``login_failed``)."""
    _append([_event(action, user=user, target=target, detail=detail, ip=ip)])


def record_batch(action: str, user: str, items: list[tuple[str, str]]) -> None:
    """Record many events of one action in a single store write.

    ``items`` is a list of ``(target, detail)`` pairs — used by bulk file
    deletion so a 500-item delete does not mean 500 separate writes.
    """
    _append([_event(action, user=user, target=target, detail=detail) for target, detail in items])


def list_events(
    *,
    user: str | None = None,
    action: str | None = None,
    q: str | None = None,
    limit: int = 500,
    offset: int = 0,
) -> dict:
    """Filtered audit listing, newest first.

    ``user``/``action`` match case-insensitively; ``q`` is a case-insensitive
    substring over user/action/target/detail. ``limit=0`` means no limit.
    """
    try:
        data = _STORE.load()
    except Exception:  # noqa: BLE001 — a corrupt store must not 500 the UI
        logger.error("Could not load the audit store", exc_info=True)
        data = _default_store()
    events = data.get("events") or []

    if user:
        needle = user.lower()
        events = [e for e in events if str(e.get("user", "")).lower() == needle]
    if action:
        needle = action.lower()
        events = [e for e in events if str(e.get("action", "")).lower() == needle]
    if q:
        needle = q.lower()
        events = [
            e
            for e in events
            if needle in " ".join(str(e.get(k, "")) for k in ("user", "action", "target", "detail")).lower()
        ]

    events.sort(key=lambda e: str(e.get("ts", "")), reverse=True)
    total = len(events)
    page = events[offset:] if limit <= 0 else events[offset : offset + limit]
    return {"events": page, "total": total, "limit": limit, "offset": offset}


def sweep() -> int:
    """Drop events older than ``RETENTION_DAYS`` and trim to the cap.

    Returns the number of removed events. Called at startup; the write-time
    cap already bounds the store between restarts.
    """

    def _mutate(store: dict) -> int:
        items = store.get("events") or []
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
        kept = [e for e in items if str(e.get("ts", "")) >= cutoff]
        removed = len(items) - len(kept)
        overflow = len(kept) - MAX_EVENTS
        if overflow > 0:
            kept = kept[overflow:]
            removed += overflow
        store["events"] = kept
        return removed

    try:
        removed = _STORE.update(_mutate)
        if removed:
            logger.info("Audit sweep removed %d event(s)", removed)
        return removed
    except Exception:  # noqa: BLE001 — startup must survive a bad store
        logger.error("Audit sweep failed", exc_info=True)
        return 0
