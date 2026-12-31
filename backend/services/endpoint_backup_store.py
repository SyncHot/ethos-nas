"""Endpoint Backup store: devices, schedules, history."""

import logging
import time
import uuid
from typing import Optional

logger = logging.getLogger("ethos-nas.services.endpoint_backup_store")

from backend.config import settings
from backend.services import json_store

DEVICES_FILE = settings.DATA_DIR / "endpoint_backup_devices.json"
SCHEDULES_FILE = settings.DATA_DIR / "endpoint_backup_schedules.json"
HISTORY_FILE = settings.DATA_DIR / "endpoint_backup_history.json"

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def new_id() -> str:
    return str(uuid.uuid4())[:8]

def _store(path):
    return json_store.get(path, dict, version=1)

def load_devices() -> list[dict]:
    return _store(DEVICES_FILE).load().get("devices", [])

def save_devices(devices: list[dict]) -> None:
    _store(DEVICES_FILE).save({"devices": devices})

def load_schedules() -> list[dict]:
    return _store(SCHEDULES_FILE).load().get("schedules", [])

def save_schedules(schedules: list[dict]) -> None:
    _store(SCHEDULES_FILE).save({"schedules": schedules})

def load_history() -> list[dict]:
    return _store(HISTORY_FILE).load().get("history", [])

def save_history(history: list[dict]) -> None:
    _store(HISTORY_FILE).save({"history": history[:200]})

def find_device(device_id: str) -> Optional[dict]:
    for d in load_devices():
        if d.get("id") == device_id:
            return d
    return None

def find_schedule(schedule_id: str) -> Optional[dict]:
    for s in load_schedules():
        if s.get("id") == schedule_id:
            return s
    return None

def add_device(device: dict) -> dict:
    devices = load_devices()
    device = {**device, "id": device.get("id") or new_id(), "created_at": now_iso()}
    devices.append(device)
    save_devices(devices)
    return device

def update_device(device_id: str, updates: dict) -> Optional[dict]:
    devices = load_devices()
    for i, d in enumerate(devices):
        if d.get("id") == device_id:
            d.update(updates)
            d["updated_at"] = now_iso()
            devices[i] = d
            save_devices(devices)
            return d
    return None

def delete_device(device_id: str) -> bool:
    devices = [d for d in load_devices() if d.get("id") != device_id]
    if len(devices) == len(load_devices()):
        return False
    save_devices(devices)
    return True

def add_schedule(schedule: dict) -> dict:
    schedules = load_schedules()
    schedule = {**schedule, "id": schedule.get("id") or new_id(), "created_at": now_iso()}
    schedules.append(schedule)
    save_schedules(schedules)
    return schedule

def update_schedule(schedule_id: str, updates: dict) -> Optional[dict]:
    schedules = load_schedules()
    for i, s in enumerate(schedules):
        if s.get("id") == schedule_id:
            s.update(updates)
            s["updated_at"] = now_iso()
            schedules[i] = s
            save_schedules(schedules)
            return s
    return None

def delete_schedule(schedule_id: str) -> bool:
    schedules = [s for s in load_schedules() if s.get("id") != schedule_id]
    if len(schedules) == len(load_schedules()):
        return False
    save_schedules(schedules)
    return True

def append_history(entry: dict) -> None:
    history = load_history()
    entry = {**entry, "id": entry.get("id") or new_id(), "timestamp": now_iso()}
    history.insert(0, entry)
    save_history(history)