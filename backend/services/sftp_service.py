"""SFTP user management — chroot, keys, audit sessions.

Simplified parity implementation for gap-analysis ticket #676.
"""

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.services import json_store, audit_service

logger = logging.getLogger("ethos-nas.services.sftp_service")

DATA_FILE = settings.DATA_DIR / "sftp_users.json"
SCHEMA_VERSION = 1

_HELPER = settings.SFTP_HELPER or "/usr/local/bin/ethos-sftp-config"

def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "users": []}

_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION)

def _mutate(fn):
    def wrapper():
        return _STORE.update(fn)
    return wrapper

def list_users() -> dict:
    data = _STORE.load()
    users = data.get("users", [])
    return {"users": users, "total": len(users)}

def get_user(username: str) -> dict | None:
    for u in _STORE.load().get("users", []):
        if u.get("username") == username:
            return u
    return None

def _call_helper(request: dict) -> dict:
    try:
        proc = subprocess.run(
            [_HELPER],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        logger.error("SFTP helper failed", exc_info=True)
        raise RuntimeError("SFTP helper unavailable") from exc
    if proc.returncode != 0:
        logger.error("SFTP helper error: %s", proc.stderr)
        raise RuntimeError(f"SFTP helper error: {proc.stderr}")
    try:
        return json.loads(proc.stdout)
    except Exception:
        return {"ok": True}

def create_user(username: str, chroot_path: str, enabled: bool = True) -> dict:
    if not username or not chroot_path:
        raise ValueError("username and chroot_path required")
    if get_user(username):
        raise ValueError("User already configured")
    # basic path validation
    if not chroot_path.startswith("/"):
        raise ValueError("chroot_path must be absolute")
    # ensure user exists via helper
    req = {"action": "create", "username": username, "chroot_path": chroot_path, "enabled": bool(enabled)}
    _call_helper(req)
    def _mut(state):
        users = state.setdefault("users", [])
        users.append({
            "username": username,
            "chroot_path": chroot_path,
            "enabled": bool(enabled),
            "keys": [],
        })
    _STORE.update(_mut)
    audit_service.record("sftp.user_created", user="admin", target=username, detail=f"chroot={chroot_path}")
    return {"ok": True, "username": username}

def delete_user(username: str) -> dict:
    def _mut(state):
        users = [u for u in state.get("users", []) if u.get("username") != username]
        return state
    _STORE.update(_mut)
    _call_helper({"action": "delete", "username": username})
    audit_service.record("sftp.user_deleted", user="admin", target=username)
    return {"ok": True}

def add_key(username: str, public_key: str) -> dict:
    if not public_key.startswith("ssh-"):
        raise ValueError("Invalid public key")
    def _mut(state):
        for u in state.get("users", []):
            if u.get("username") == username:
                if public_key not in u.get("keys", []):
                    u.setdefault("keys", []).append(public_key)
                break
        else:
            raise ValueError("User not found")
    _STORE.update(_mut)
    _call_helper({"action": "add_key", "username": username, "public_key": public_key})
    audit_service.record("sftp.key_added", user="admin", target=username, detail="key_rotated")
    return {"ok": True}

def remove_key(username: str, public_key: str) -> dict:
    def _mut(state):
        for u in state.get("users", []):
            if u.get("username") == username:
                keys = u.get("keys", [])
                u["keys"] = [k for k in keys if k != public_key]
                break
    _STORE.update(_mut)
    _call_helper({"action": "remove_key", "username": username, "public_key": public_key})
    audit_service.record("sftp.key_removed", user="admin", target=username)
    return {"ok": True}

def set_enabled(username: str, enabled: bool) -> dict:
    def _mut(state):
        for u in state.get("users", []):
            if u.get("username") == username:
                u["enabled"] = bool(enabled)
                break
    _STORE.update(_mut)
    _call_helper({"action": "set_enabled", "username": username, "enabled": bool(enabled)})
    audit_service.record("sftp.user_enabled" if enabled else "sftp.user_disabled", user="admin", target=username)
    return {"ok": True}