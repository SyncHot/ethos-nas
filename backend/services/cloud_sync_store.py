"""Cloud Sync store (rclone-based).

Stores schedules and history under settings.DATA_DIR.
"""
import copy
import logging
import os
import time
import uuid
from typing import Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.cloud_sync_store")

SCHEDULES_FILE = settings.DATA_DIR / "cloud_sync_schedules.json"
HISTORY_FILE = settings.DATA_DIR / "cloud_sync_history.json"

SCHEMA_VERSION = 1
HISTORY_LIMIT = 200

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def new_id() -> str:
    return str(uuid.uuid4())[:8]

def norm_direction(value: str) -> str:
    v = (value or "oneway_up").strip().lower()
    if v in ("oneway_up", "up", "upload"):
        return "oneway_up"
    if v in ("oneway_down", "down", "download"):
        return "oneway_down"
    if v in ("twoway", "two-way", "two way", "sync"):
        return "twoway"
    return "oneway_up"

def norm_schedule(raw: dict) -> dict:
    out = copy.deepcopy(raw or {})
    out["id"] = out.get("id") or new_id()
    out["name"] = str(out.get("name") or "").strip()[:120]
    out["enabled"] = bool(out.get("enabled", True))
    out["cron"] = str(out.get("cron") or "0 2 * * *").strip()
    out["source"] = os.path.abspath(str(out.get("source") or ""))
    out["remote"] = str(out.get("remote") or "").strip()[:120]
    out["remote_path"] = str(out.get("remote_path") or "").strip().strip("/")
    direction = out.get("direction")
    out["direction"] = norm_direction(direction if isinstance(direction, str) else "oneway_up")
    out["bwlimit"] = str(out.get("bwlimit") or "").strip()[:20]
    out.setdefault("created_at", now_iso())
    return out

_SCHEDULES_STORE = json_store.get(
    SCHEDULES_FILE, lambda: {"schedules": []}, version=SCHEMA_VERSION
)
_HISTORY_STORE = json_store.get(
    HISTORY_FILE, lambda: {"history": []}, version=SCHEMA_VERSION
)

def load_schedules() -> list[dict]:
    data = _SCHEDULES_STORE.load()
    return [norm_schedule(s) for s in (data.get("schedules") or []) if isinstance(s, dict)]

def find_schedule(schedule_id: str) -> Optional[dict]:
    for s in load_schedules():
        if s.get("id") == schedule_id:
            return s
    return None

def add_schedule(schedule: dict) -> dict:
    entry = norm_schedule(schedule)
    def _add(data):
        data.setdefault("schedules", []).append(entry)
        return entry
    return _SCHEDULES_STORE.update(_add)

def replace_schedule(schedule_id: str, updates: dict) -> Optional[dict]:
    def _apply(data):
        for i, cur in enumerate(data.get("schedules") or []):
            if cur.get("id") != schedule_id:
                continue
            merged = norm_schedule({**cur, **updates})
            merged["id"] = schedule_id
            data["schedules"][i] = merged
            return merged
        return None
    return _SCHEDULES_STORE.update(_apply)

def delete_schedule(schedule_id: str) -> bool:
    def _apply(data):
        lst = data.get("schedules") or []
        before = len(lst)
        data["schedules"] = [s for s in lst if s.get("id") != schedule_id]
        return len(lst) != len(data["schedules"])
    return _SCHEDULES_STORE.update(_apply)

def patch_schedule(schedule_id: str, fields: dict) -> None:
    def _apply(data):
        for cur in data.get("schedules") or []:
            if cur.get("id") == schedule_id:
                cur.update(fields)
                return
    _SCHEDULES_STORE.update(_apply)

def load_history() -> list[dict]:
    data = _HISTORY_STORE.load()
    return data.get("history") or []

def add_history(entry: dict) -> None:
    def _add(data):
        hist = data.setdefault("history", [])
        hist.insert(0, entry)
        if len(hist) > HISTORY_LIMIT:
            data["history"] = hist[:HISTORY_LIMIT]
    _HISTORY_STORE.update(_add)

def public_schedule(schedule: dict) -> dict:
    # mask credentials (none stored) and return safe view
    return {
        "id": schedule.get("id"),
        "name": schedule.get("name"),
        "enabled": schedule.get("enabled"),
        "cron": schedule.get("cron"),
        "source": schedule.get("source"),
        "remote": schedule.get("remote"),
        "remote_path": schedule.get("remote_path"),
        "direction": schedule.get("direction"),
        "bwlimit": schedule.get("bwlimit"),
        "last_run_at": schedule.get("last_run_at"),
        "last_status": schedule.get("last_status"),
        "last_error": schedule.get("last_error"),
        "created_at": schedule.get("created_at"),
    }