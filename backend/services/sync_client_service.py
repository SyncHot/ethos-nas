"""Sync client service — headless daemon state for desktop sync.

Minimal implementation for parity ticket #674:
- stores jobs, selective excludes, pause/resume state
- conflict copies are stubbed (future)
- block-level delta is stubbed (future)
"""

import logging
from pathlib import Path
from typing import List, Dict, Any

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.sync_client_service")
STORE_FILE = "sync_client.json"
VERSION = 1


def _store():
    return json_store.get(settings.DATA_DIR / STORE_FILE, dict, version=VERSION)


def _default_state() -> Dict[str, Any]:
    return {
        "jobs": [],
        "pairing_code": None,
        "paired_devices": [],
    }


def get_state() -> Dict[str, Any]:
    s = _store()
    state = s.load()
    if not isinstance(state, dict):
        state = _default_state()
    # ensure defaults present
    if "jobs" not in state:
        state["jobs"] = []
    if "pairing_code" not in state:
        state["pairing_code"] = None
    if "paired_devices" not in state:
        state["paired_devices"] = []
    return state


def save_state(state: Dict[str, Any]) -> None:
    _store().save(state)


def list_jobs() -> List[Dict[str, Any]]:
    return get_state().get("jobs", [])


def get_job(job_id: str) -> Dict[str, Any] | None:
    for job in list_jobs():
        if job.get("id") == job_id:
            return job
    return None


def create_job(name: str, source_path: str, target_path: str) -> Dict[str, Any]:
    state = get_state()
    jobs = state.get("jobs", [])
    job_id = f"job-{len(jobs) + 1}"
    job = {
        "id": job_id,
        "name": name,
        "source_path": source_path,
        "target_path": target_path,
        "enabled": True,
        "paused": False,
        "selective_excludes": [],
        "last_sync": None,
        "conflict_count": 0,
    }
    jobs.append(job)
    state["jobs"] = jobs
    save_state(state)
    logger.info("Sync client job created: %s", job_id)
    return job


def set_paused(job_id: str, paused: bool) -> bool:
    state = get_state()
    for job in state.get("jobs", []):
        if job.get("id") == job_id:
            job["paused"] = paused
            save_state(state)
            logger.info("Sync client job %s paused=%s", job_id, paused)
            return True
    return False


def update_selective_excludes(job_id: str, excludes: List[str]) -> bool:
    state = get_state()
    for job in state.get("jobs", []):
        if job.get("id") == job_id:
            job["selective_excludes"] = excludes
            save_state(state)
            logger.info("Sync client job %s selective excludes updated", job_id)
            return True
    return False


def get_pairing_code() -> str | None:
    return get_state().get("pairing_code")


def rotate_pairing_code() -> str:
    import secrets

    state = get_state()
    code = "ETHOS-" + secrets.token_hex(3).upper()
    state["pairing_code"] = code
    save_state(state)
    logger.info("Sync client pairing code rotated: %s", code)
    return code


def pair_device(device_id: str, device_name: str) -> bool:
    state = get_state()
    devices = state.get("paired_devices", [])
    if any(d.get("id") == device_id for d in devices):
        return False
    devices.append({"id": device_id, "name": device_name, "paired_at": None})
    state["paired_devices"] = devices
    save_state(state)
    logger.info("Sync client device paired: %s", device_id)
    return True
