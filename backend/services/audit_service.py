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

import hashlib
import json
import logging
from pathlib import Path
import uuid
from datetime import datetime, timedelta, timezone

from backend.config import settings
from backend.services import json_store, task_registry

logger = logging.getLogger("ethos-nas.services.audit_service")

DATA_FILE = settings.DATA_DIR / "audit.json"
CONFIG_FILE = settings.DATA_DIR / "audit_config.json"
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

_CONFIG_DEFAULT = {
    "retention_days": RETENTION_DAYS,
    "archive_path": str(settings.DATA_DIR / "audit_archive"),
    "forwarding_enabled": False,
    "syslog_host": "",
    "syslog_port": 514,
    "syslog_transport": "udp",
    "webhook_url": "",
    "webhook_headers": {},
    "hash_chain_enabled": False,
}
_CONFIG_STORE = json_store.get(CONFIG_FILE, lambda: _CONFIG_DEFAULT.copy(), version=1)


def get_config() -> dict:
    return _CONFIG_STORE.load().copy()


def set_config(cfg: dict) -> None:
    try:

        def _mutate(store: dict) -> dict:
            store.clear()
            store.update(cfg)
            return store

        _CONFIG_STORE.update(_mutate)
    except Exception:
        logger.error("Could not persist audit config", exc_info=True)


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


def _compute_hash(event: dict, prev_hash: str) -> str:
    payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
    h = hashlib.sha256((prev_hash + payload).encode()).hexdigest()
    return h


async def _forward_event(event: dict, cfg: dict) -> None:
    try:
        # Syslog RFC5424 forwarding
        syslog_host = cfg.get("syslog_host")
        if syslog_host:
            import socket

            transport = cfg.get("syslog_transport", "udp").lower()
            port = int(cfg.get("syslog_port", 514))
            # Build RFC5424 message
            ts = event.get("ts", "")
            # Convert to syslog timestamp
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                syslog_ts = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                syslog_ts = ts
            msg_id = event.get("id", "")
            user = event.get("user", "")
            action = event.get("action", "")
            target = event.get("target", "")
            # Structured data
            structured = f'[audit@1 eventId="{msg_id}" user="{user}" action="{action}" target="{target}"]'
            # RFC5424 format
            syslog_msg = f"<14>1 {syslog_ts} ethos-nas audit - - {structured} {json.dumps(event)}"
            data = syslog_msg.encode()
            if transport == "tcp":
                with socket.create_connection((syslog_host, port), timeout=2) as s:
                    s.sendall(data)
            else:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.sendto(data, (syslog_host, port))
        # Webhook forwarding
        webhook_url = cfg.get("webhook_url")
        if webhook_url:
            import aiohttp  # type: ignore

            headers = cfg.get("webhook_headers", {})
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                await session.post(webhook_url, json=event, headers=headers)
    except Exception:
        logger.error("Audit forwarding failed for event %s", event.get("id"), exc_info=True)


def _append(events: list[dict]) -> None:
    """Append events and trim to the cap. Never raises."""
    if not events:
        return
    cfg = get_config()
    hash_chain = cfg.get("hash_chain_enabled", False)
    forwarding = cfg.get("forwarding_enabled", False)
    try:

        def _mutate(store: dict) -> int:
            items = store.setdefault("events", [])
            # Apply hash chain if enabled
            if hash_chain:
                prev = items[-1].get("hash") if items else "0"
                for ev in events:
                    # compute hash over event data without hash/prev_hash fields
                    ev_copy = {k: v for k, v in ev.items() if k not in ("hash", "prev_hash")}
                    payload = json.dumps(ev_copy, sort_keys=True, separators=(",", ":"))
                    ev_hash = hashlib.sha256((prev + payload).encode()).hexdigest()
                    ev["prev_hash"] = prev
                    ev["hash"] = ev_hash
                    prev = ev_hash
            items.extend(events)
            overflow = len(items) - MAX_EVENTS
            if overflow > 0:
                del items[:overflow]
            return len(items)

        _STORE.update(_mutate)
        # Forwarding (non-blocking)
        if forwarding:
            for ev in events:
                # schedule forwarding
                try:
                    task_registry.spawn(_forward_event(ev, cfg))
                except Exception:
                    logger.error("Forwarding task creation failed", exc_info=True)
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


def export_events(
    *, user: str | None = None, action: str | None = None, q: str | None = None, limit: int = 0
) -> list[dict]:
    """Return filtered events for export (CSV/JSON)."""
    data = list_events(user=user, action=action, q=q, limit=limit, offset=0)
    return data["events"]


def export_csv(*, user: str | None = None, action: str | None = None, q: str | None = None, limit: int = 0) -> str:
    events = export_events(user=user, action=action, q=q, limit=limit)
    import csv
    from io import StringIO

    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "ts", "user", "action", "target", "detail", "ip", "hash", "prev_hash"])
    for e in events:
        writer.writerow(
            [
                e.get("id", ""),
                e.get("ts", ""),
                e.get("user", ""),
                e.get("action", ""),
                e.get("target", ""),
                e.get("detail", ""),
                e.get("ip", ""),
                e.get("hash", ""),
                e.get("prev_hash", ""),
            ]
        )
    return buf.getvalue()


def verify_hash_chain() -> dict:
    """Verify integrity of hash chain. Returns {'ok': bool, 'errors': [...]}."""
    try:
        data = _STORE.load()
    except Exception:
        return {"ok": False, "errors": ["Could not load store"]}
    events = data.get("events") or []
    errors = []
    prev_hash = "0"
    for e in events:
        expected_prev = e.get("prev_hash")
        cur_hash = e.get("hash")
        if not cur_hash:
            # chain disabled for this event
            continue
        if expected_prev != prev_hash:
            errors.append(f"Chain break at {e.get('id')}: expected prev {prev_hash}, got {expected_prev}")
        # recompute
        ev_copy = {k: v for k, v in e.items() if k not in ("hash", "prev_hash")}
        payload = json.dumps(ev_copy, sort_keys=True, separators=(",", ":"))
        # include hash fields in computation? Use stored values
        # Recompute using same method as creation
        # For verification, compute hash of event without hash fields using prev_hash
        computed = hashlib.sha256((str(expected_prev or "") + payload).encode()).hexdigest()
        if computed != cur_hash:
            errors.append(f"Hash mismatch at {e.get('id')}: expected {cur_hash}, computed {computed}")
        prev_hash = cur_hash
    return {"ok": len(errors) == 0, "errors": errors}


def sweep() -> int:
    """Drop events older than retention policy and trim to the cap.

    Returns the number of removed events. Called at startup; the write-time
    cap already bounds the store between restarts.
    """

    cfg = get_config()
    retention_days = int(cfg.get("retention_days", RETENTION_DAYS))
    archive_path = cfg.get("archive_path", str(settings.DATA_DIR / "audit_archive"))

    def _mutate(store: dict) -> int:
        items = store.get("events") or []
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(timespec="seconds")
        kept = [e for e in items if str(e.get("ts", "")) >= cutoff]
        removed_items = [e for e in items if str(e.get("ts", "")) < cutoff]
        removed = len(items) - len(kept)
        # Archive removed items
        if removed_items:
            try:
                Path(archive_path).mkdir(parents=True, exist_ok=True)
                date_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                archive_file = Path(archive_path) / f"audit_archive_{date_str}.jsonl"
                with archive_file.open("a", encoding="utf-8") as f:
                    for ev in removed_items:
                        f.write(json.dumps(ev, separators=(",", ":")) + "\n")
                logger.info("Archived %d audit events to %s", len(removed_items), archive_file)
            except Exception:
                logger.error("Audit archiving failed", exc_info=True)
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
