"""TOTP policy enforcement per user/group with grace period and reminders.

Policy stored in settings.DATA_DIR / "2fa_policy.json":
{
  "require_admin": bool,
  "require_all": bool,
  "require_groups": ["group1", ...],
  "grace_period_days": int,
  "remind_days_before": int
}

Per-user grace state lives in users.json under user["totp_policy"]:
{
  "grace_until": "<iso>",
  "last_reminder": "<iso>"
}
"""

from __future__ import annotations

import grp
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from backend.config import settings
from backend.services import json_store, users_store

logger = logging.getLogger("ethos-nas.services.totp_policy_service")

POLICY_PATH = settings.DATA_DIR / "2fa_policy.json"
_POLICY_STORE = json_store.get(POLICY_PATH, dict, version=1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(iso: str) -> datetime:
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


def load_policy() -> dict:
    data = _POLICY_STORE.load()
    # defaults
    defaults = {
        "require_admin": False,
        "require_all": False,
        "require_groups": [],
        "grace_period_days": 7,
        "remind_days_before": 3,
    }
    for k, v in defaults.items():
        data.setdefault(k, v)
    return data


def save_policy(policy: dict) -> None:
    _POLICY_STORE.save(policy)


def _user_record(username: str):
    return users_store.find_username(username)


def _user_groups(username: str) -> set[str]:
    groups: set[str] = set()
    try:
        for g in grp.getgrall():
            if username in g.gr_mem or g.gr_name == username:
                groups.add(g.gr_name)
    except Exception:
        logger.debug("Could not enumerate groups for %s", username)
    return groups


def is_totp_required(username: str) -> bool:
    policy = load_policy()
    user = _user_record(username)
    if not user:
        return False
    role = str(user.get("role") or "user").lower()
    if policy.get("require_all"):
        return True
    if policy.get("require_admin") and role == "admin":
        return True
    required_groups = set(policy.get("require_groups") or [])
    if required_groups:
        user_groups = _user_groups(username)
        if required_groups & user_groups:
            return True
    return False


def _get_policy_state(user: dict) -> dict:
    state = user.get("totp_policy") or {}
    if not isinstance(state, dict):
        state = {}
    return state


def get_grace_deadline(username: str) -> Optional[datetime]:
    user = _user_record(username)
    if not user:
        return None
    state = _get_policy_state(user)
    iso = state.get("grace_until")
    if not iso:
        return None
    try:
        return _parse_iso(iso)
    except Exception:
        return None


def set_grace_deadline(username: str, days: Optional[int] = None) -> None:
    policy = load_policy()
    days = days if days is not None else int(policy.get("grace_period_days") or 7)
    until = datetime.now(timezone.utc) + timedelta(days=days)

    def _mutate(users: list[dict]) -> None:
        u = next((x for x in users if x.get("username") == username), None)
        if not u:
            return
        state = _get_policy_state(u)
        state["grace_until"] = until.isoformat().replace("+00:00", "Z")
        u["totp_policy"] = state

    users_store.update(_mutate)
    logger.info("Set TOTP grace deadline for %s to %s", username, until.isoformat())


def clear_grace(username: str) -> None:
    def _mutate(users: list[dict]) -> None:
        u = next((x for x in users if x.get("username") == username), None)
        if not u:
            return
        state = _get_policy_state(u)
        state.pop("grace_until", None)
        u["totp_policy"] = state

    users_store.update(_mutate)


def should_remind(username: str) -> bool:
    policy = load_policy()
    remind_days = int(policy.get("remind_days_before") or 3)
    deadline = get_grace_deadline(username)
    if not deadline:
        return False
    now = datetime.now(timezone.utc)
    if deadline <= now:
        return False
    remaining = (deadline - now).days
    if remaining > remind_days:
        return False
    user = _user_record(username)
    if not user:
        return False
    state = _get_policy_state(user)
    last = state.get("last_reminder")
    if last:
        try:
            last_dt = _parse_iso(last)
            if (now - last_dt).days < 1:
                return False
        except Exception:
            # harmless: malformed timestamp, treat as needing reminder
            pass
    return True


def record_reminder(username: str) -> None:
    def _mutate(users: list[dict]) -> None:
        u = next((x for x in users if x.get("username") == username), None)
        if not u:
            return
        state = _get_policy_state(u)
        state["last_reminder"] = _now_iso()
        u["totp_policy"] = state

    users_store.update(_mutate)


def enforce_login(username: str) -> tuple[bool, str]:
    """Return (allowed, reason). Reason values: 'ok', 'grace', 'required', 'blocked'."""
    if not is_totp_required(username):
        return True, "ok"
    user = _user_record(username)
    if not user:
        return False, "blocked"
    # check TOTP enabled
    totp_cfg = user.get("totp") or {}
    enabled = bool(totp_cfg.get("enabled")) and bool(totp_cfg.get("secret"))
    if enabled:
        return True, "ok"
    deadline = get_grace_deadline(username)
    now = datetime.now(timezone.utc)
    if not deadline:
        # first time policy applies: set grace
        set_grace_deadline(username)
        deadline = get_grace_deadline(username)
    if deadline and deadline > now:
        return True, "grace"
    # grace expired or not set
    return False, "required"
