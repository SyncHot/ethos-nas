"""Password policy enforcement: strength, expiration, history, per-account lockout.

Config lives in <DATA_DIR>/password_policy.json (json_store). User metadata is stored
in users.json: password_last_changed (ISO), password_history (list of SHA-256 hashes
with a pepper), account_lockout (strikes, locked_until epoch).

The helper never sees the policy — it only validates length/classes on the UI side
and records the hash after the helper succeeded. Passwords are never stored in
cleartext; history uses HMAC-SHA256 with a secret pepper from settings.
"""

import hashlib
import hmac
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from backend.config import settings
from backend.services import json_store, users_store, audit_service

logger = logging.getLogger("ethos-nas.services.password_policy")

_POLICY_PATH = settings.DATA_DIR / "password_policy.json"
_POLICY_STORE = json_store.get(_POLICY_PATH, dict, version=1)

_DEFAULT_POLICY = {
    "enabled": True,
    "min_length": 12,
    "require_uppercase": True,
    "require_lowercase": True,
    "require_digit": True,
    "require_special": True,
    "expiration_days": 90,
    "history_count": 5,
    "lockout_max_attempts": 5,
    "lockout_window_seconds": 900,
    "lockout_duration_minutes": 30,
}

secret = getattr(settings, "SECRET_KEY", None)
_PEPper = secret.encode() if isinstance(secret, str) else b"ethos-password-pepper"

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _load_policy() -> dict:
    data = _POLICY_STORE.load()
    if not isinstance(data, dict):
        return dict(_DEFAULT_POLICY)
    merged = dict(_DEFAULT_POLICY)
    merged.update({k: v for k, v in data.items() if k in _DEFAULT_POLICY})
    return merged

def get_config() -> dict:
    return _load_policy()

def _save_policy(policy: dict) -> None:
    _POLICY_STORE.save(policy)

def set_config(**kwargs) -> dict:
    policy = _load_policy()
    for k, v in kwargs.items():
        if k in _DEFAULT_POLICY:
            policy[k] = v
    _save_policy(policy)
    logger.info("Password policy updated: %s", kwargs)
    return policy

def _hash_password(pw: str) -> str:
    return hmac.new(_PEPper, pw.encode("utf-8"), hashlib.sha256).hexdigest()

def validate_strength(password: str) -> None:
    policy = _load_policy()
    if not policy.get("enabled"):
        return
    min_len = int(policy.get("min_length", _DEFAULT_POLICY["min_length"]))
    if len(password) < min_len:
        raise ValueError(f"Password must be at least {min_len} characters")
    if policy.get("require_uppercase") and not any(c.isupper() for c in password):
        raise ValueError("Password must contain an uppercase letter")
    if policy.get("require_lowercase") and not any(c.islower() for c in password):
        raise ValueError("Password must contain a lowercase letter")
    if policy.get("require_digit") and not any(c.isdigit() for c in password):
        raise ValueError("Password must contain a digit")
    if policy.get("require_special") and not any(not c.isalnum() for c in password):
        raise ValueError("Password must contain a special character")

def _user_record(username: str):
    user = users_store.find_username(username)
    if not user:
        raise ValueError("Unknown user")
    return user

def is_expired(username: str) -> bool:
    policy = _load_policy()
    days = int(policy.get("expiration_days", 0))
    if days <= 0:
        return False
    user = _user_record(username)
    changed = user.get("password_last_changed")
    if not changed:
        return False
    try:
        ts = datetime.fromisoformat(changed.replace("Z", "+00:00"))
    except Exception:
        return False
    age = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).days
    return age >= days

def _prune_history(history: list) -> list:
    return history[-int(_load_policy().get("history_count", 5)):]

def check_history(username: str, new_password: str) -> None:
    policy = _load_policy()
    if not policy.get("enabled"):
        return
    count = int(policy.get("history_count", 0))
    if count <= 0:
        return
    user = _user_record(username)
    hist = user.get("password_history") or []
    new_hash = _hash_password(new_password)
    if new_hash in hist:
        raise ValueError(f"Password has been used recently (history depth {count})")

def record_password_change(username: str, password: str) -> None:
    policy = _load_policy()
    if not policy.get("enabled"):
        return
    user = _user_record(username)
    new_hash = _hash_password(password)
    hist = list(user.get("password_history") or [])
    hist.append(new_hash)
    hist = _prune_history(hist)
    def _mutate(users):
        for u in users:
            if u.get("username") == username:
                u["password_last_changed"] = _now_iso()
                u["password_history"] = hist
                return u
    users_store.update(_mutate)
    audit_service.record("password_changed", user=username, target="account", detail="policy enforced")

def _lockout_state(user: dict) -> dict:
    return {
        "strikes": int(user.get("lockout_strikes") or 0),
        "locked_until": float(user.get("lockout_until") or 0),
    }

def is_locked(username: str) -> tuple[bool, Optional[int]]:
    user = users_store.find_username(username)
    if not user:
        return False, None
    now = time.time()
    locked_until = float(user.get("lockout_until") or 0)
    if locked_until > now:
        return True, int(locked_until - now)
    return False, None

def record_login_failure(username: str) -> Optional[dict]:
    policy = _load_policy()
    if not policy.get("enabled"):
        return None
    user = _user_record(username)
    now = time.time()
    failures = user.get("lockout_failures") or []
    # prune old
    window = int(policy.get("lockout_window_seconds", 900))
    failures = [t for t in failures if now - float(t) < window]
    failures.append(now)
    strikes = user.get("lockout_strikes", 0) + 1
    locked = None
    max_attempts = int(policy.get("lockout_max_attempts", 5))
    if len(failures) >= max_attempts:
        duration = int(policy.get("lockout_duration_minutes", 30))
        locked_until = now + duration * 60
        def _mutate(users):
            for u in users:
                if u.get("username") == username:
                    u["lockout_strikes"] = strikes
                    u["lockout_until"] = locked_until
                    u["lockout_failures"] = []
                    return u
        users_store.update(_mutate)
        audit_service.record("account_locked", user=username, target="account", detail=f"per-account lockout after {len(failures)} failures")
        logger.warning("Account %s locked for %d minutes after %d failures", username, duration, len(failures))
        locked = {"until": locked_until, "strikes": strikes}
    else:
        def _mutate(users):
            for u in users:
                if u.get("username") == username:
                    u["lockout_strikes"] = strikes
                    u["lockout_failures"] = failures
                    return u
        users_store.update(_mutate)
    return locked

def record_login_success(username: str) -> None:
    user = users_store.find_username(username)
    if not user:
        return
    def _mutate(users):
        for u in users:
            if u.get("username") == username:
                u.pop("lockout_strikes", None)
                u.pop("lockout_until", None)
                u.pop("lockout_failures", None)
                return u
    users_store.update(_mutate)

def unlock_account(username: str, actor: str = "") -> bool:
    user = users_store.find_username(username)
    if not user:
        return False
    def _mutate(users):
        for u in users:
            if u.get("username") == username:
                u.pop("lockout_strikes", None)
                u.pop("lockout_until", None)
                u.pop("lockout_failures", None)
                return u
    users_store.update(_mutate)
    audit_service.record("account_unlocked", user=username, target="account", detail=f"manual unlock by {actor}" if actor else "manual unlock")
    logger.info("Account %s unlocked by %s", username, actor or "system")
    return True