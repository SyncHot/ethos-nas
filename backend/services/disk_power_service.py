"""EthOS NAS — Disk Power / Spin-down Service (#659).

Per-disk (or per-group) idle timeout, quiet hours and spin-down state.
Settings are persisted via versioned json_store. Actual spin-down is
delegated to a system helper (hdparm / systemd); this service provides the
configuration layer and UI status.

Rules:
- Store versioned (version=1) with migrate callable.
- Max entries capped at 256 (small admin-managed set).
- Quiet hours are a daily window; spin-down is suppressed inside it.
- Exclusions for active services are handled by the UI, not stored here.
"""

import logging
import re
import uuid
from datetime import datetime, time, timezone
from pathlib import Path

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.disk_power_service")

DATA_FILE = settings.DATA_DIR / "disk_power.json"
SCHEMA_VERSION = 1
MAX_ENTRIES = 256

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "entries": []}


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("disk power store is not an object with an entries list")
    data["entries"] = [e for e in data["entries"] if isinstance(e, dict) and e.get("id")]
    return data


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=_migrate)


def _validate_time(t: str) -> str:
    if not t:
        return ""
    if not _TIME_RE.match(t):
        raise ValueError("Time must be HH:MM (24-hour)")
    return t


def _validate_timeout(v: int) -> int:
    if not isinstance(v, int) or not (1 <= v <= 1440):
        raise ValueError("Timeout must be an integer between 1 and 1440 minutes")
    return v


def _clean_entry(raw: dict) -> dict:
    disk_id = str(raw.get("disk_id") or "").strip()
    if not disk_id:
        raise ValueError("disk_id is required")
    group = str(raw.get("group") or "").strip()[:64]
    timeout = _validate_timeout(int(raw.get("timeout_idle_minutes") or 30))
    quiet_start = _validate_time(str(raw.get("quiet_start") or ""))
    quiet_end = _validate_time(str(raw.get("quiet_end") or ""))
    enabled = bool(raw.get("enabled", True))
    return {
        "id": str(raw.get("id") or uuid.uuid4().hex[:12]),
        "disk_id": disk_id,
        "group": group,
        "timeout_idle_minutes": timeout,
        "quiet_start": quiet_start,
        "quiet_end": quiet_end,
        "enabled": enabled,
        "created_at": str(raw.get("created_at") or _now_iso()),
        "updated_at": _now_iso(),
    }


def list_settings() -> list[dict]:
    data = _STORE.load()
    return [e for e in data.get("entries", []) if isinstance(e, dict)]


def get_setting(entry_id: str) -> dict | None:
    for e in list_settings():
        if e.get("id") == entry_id:
            return e
    return None


def create_setting(payload: dict) -> dict:
    entry = _clean_entry(payload)

    def _mutate(store: dict) -> dict:
        entries = store.setdefault("entries", [])
        if len(entries) >= MAX_ENTRIES:
            raise ValueError(f"Disk power entry cap reached ({MAX_ENTRIES})")
        # unique per disk_id
        if any(e.get("disk_id") == entry["disk_id"] for e in entries):
            raise ValueError(f"Settings already exist for disk {entry['disk_id']}")
        entries.append(entry)
        return entry

    try:
        return _STORE.update(_mutate)
    except ValueError:
        raise
    except Exception:
        logger.error("Could not persist disk power entry", exc_info=True)
        raise ValueError("Could not save disk power entry") from None


def update_setting(entry_id: str, payload: dict) -> dict | None:
    updated = None

    def _mutate(store: dict) -> None:
        nonlocal updated
        for idx, e in enumerate(store.get("entries", [])):
            if not isinstance(e, dict) or e.get("id") != entry_id:
                continue
            merged = {**e, **payload}
            cleaned = _clean_entry(merged)
            cleaned["id"] = entry_id
            cleaned["created_at"] = e.get("created_at") or cleaned["created_at"]
            store["entries"][idx] = cleaned
            updated = cleaned
            return
        raise ValueError(f"Unknown disk power entry: {entry_id}")

    try:
        _STORE.update(_mutate)
    except ValueError:
        raise
    except Exception:
        logger.error("Could not update disk power entry %s", entry_id, exc_info=True)
        raise ValueError("Could not save disk power entry") from None
    return updated


def delete_setting(entry_id: str) -> bool:
    removed = False

    def _mutate(store: dict) -> bool:
        nonlocal removed
        entries = store.get("entries", [])
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("id") == entry_id)]
        removed = len(kept) != len(entries)
        store["entries"] = kept
        return removed

    try:
        _STORE.update(_mutate)
    except Exception:
        logger.error("Could not delete disk power entry %s", entry_id, exc_info=True)
        return False
    return removed


def _parse_time(t: str | None) -> time | None:
    if not t:
        return None
    try:
        h, m = map(int, t.split(":"))
        return time(h, m)
    except Exception:
        return None


def is_quiet_now(entry: dict | None, now: datetime | None = None) -> bool:
    if not entry:
        return False
    now = now or datetime.now(timezone.utc)
    start = _parse_time(entry.get("quiet_start"))
    end = _parse_time(entry.get("quiet_end"))
    if not start or not end:
        return False
    local = now.time()
    if start <= end:
        return start <= local <= end
    # window crosses midnight
    return local >= start or local <= end


def should_spindown(entry: dict | None, idle_minutes: int, now: datetime | None = None) -> bool:
    if not entry:
        return False
    if not entry.get("enabled"):
        return False
    if is_quiet_now(entry, now):
        return False
    return idle_minutes >= entry.get("timeout_idle_minutes", 30)
