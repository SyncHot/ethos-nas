"""EthOS NAS — PAM authentication helpers

Validates user credentials against Linux PAM (pluggable authentication modules)
and manages seeding of users.json from system accounts.

Usage:
    pam_authenticate(username, password) -> bool
    seed_admin_from_system() -> dict | None   # returns seeded user or None
"""

import logging
import os

try:
    import pwd
except ImportError:  # pwd is Linux-only
    pwd = None  # type: ignore[assignment]
from datetime import datetime, timezone
from typing import Optional

from backend.services import api_keys_service, users_store

logger = logging.getLogger("ethos-nas.routers.auth_pam")

# PAM service — uses /etc/pam.d/login (system's main auth stack)
PAM_SERVICE = "login"

# Valid interactive shells that should be eligible as EthOS users
VALID_SHELLS: frozenset[str] = frozenset(
    {
        "/bin/bash",
        "/bin/zsh",
        "/bin/fish",
        "/bin/sh",
        "/usr/bin/bash",
        "/usr/bin/zsh",
        "/usr/bin/fish",
        "/usr/bin/sh",
    }
)


def pam_authenticate(username: str, password: str) -> bool:
    """Validate credentials against PAM.

    Returns True if the username/password pair authenticates successfully
    via the system's PAM stack (e.g. /etc/pam.d/login).

    Args:
        username: Linux system username.
        password: Plain-text password to verify.

    Returns:
        True on successful authentication, False otherwise.
    """
    try:
        import pamela  # type: ignore[import-untyped]

        pamela.authenticate(username, password, service=PAM_SERVICE)
        return True
    except ImportError:
        logger.warning("pamela not installed — PAM authentication unavailable")
        return False
    except Exception as exc:
        logger.debug("PAM auth failed for user %s: %s", username, exc)
        return False


def _get_eligible_system_users() -> list[dict]:
    """Return all system users with UID 1000-65534 and a valid interactive shell.

    Excludes system accounts like nobody, gdm-greeter, etc. that happen to have
    UIDs >= 1000 but shouldn't be able to log into EthOS.
    """
    eligible: list[dict] = []
    if pwd is None:  # non-POSIX host: nothing to enumerate
        return eligible
    try:
        for entry in pwd.getpwall():
            uid = entry.pw_uid
            if uid < 1000 or uid >= 65534:
                continue
            shell = entry.pw_shell or ""
            if shell not in VALID_SHELLS:
                continue
            eligible.append(
                {
                    "username": entry.pw_name,
                    "uid": uid,
                    "home": entry.pw_dir,
                }
            )
    except Exception as exc:
        logger.error("Failed to enumerate system users: %s", exc)
    return eligible


def seed_admin_from_system() -> Optional[dict]:
    """Seed the first eligible system user as admin in users.json.

    Only seeds if users.json doesn't exist yet (first boot).
    Returns the seeded user dict or None if nothing was seeded.
    """
    if users_store.load():
        return None  # already has data — don't overwrite

    eligible = _get_eligible_system_users()
    if not eligible:
        logger.warning("No eligible system users found for admin seeding")
        return None

    # Pick the first eligible user (typically 'marcin' or similar)
    sys_user = eligible[0]
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    admin_user = {
        "id": "1",
        "username": sys_user["username"],
        "role": "admin",
        "created_at": now_iso,
        "last_login": None,
        "source": "pam_system_seed",
    }

    users_store.save([admin_user])
    logger.info("Seeded admin user %s from system (UID %d)", sys_user["username"], sys_user["uid"])
    return admin_user


# ── API keys (per-user, used by the EthOS Photos/Moments Android apps) ───────
#
# The key list lives in users.json and is managed by services/api_keys_service.py
# (#189). The functions below stay as thin delegates so existing importers
# (routers/auth.py, main.py middleware, services/qb_compat.py) keep working.


def ensure_api_key(username: str) -> str:
    """Return the user's primary API key, creating a "Default" one if missing."""
    return api_keys_service.ensure_primary_key(username)


def find_user_by_api_key(api_key: str) -> Optional[dict]:
    """Look up a registered user by API key (key list incl. revoked check)."""
    return api_keys_service.find_user_by_api_key(api_key)


def regenerate_api_key(username: str) -> str:
    """Replace the user's primary API key with a fresh one and persist it."""
    key = api_keys_service.regenerate_primary(username)
    # Not registered yet — register with a fresh key.
    return key or ensure_api_key(username)


def ensure_user_registered(username: str, role: str) -> dict:
    """Ensure a username exists in users.json. Creates if missing.

    Used for auto-registration after successful PAM authentication.

    Args:
        username: The Linux username to register.
        role: Role to assign ("admin" or "user").

    Returns:
        The user dict from users.json (newly created or existing).
    """

    def _mutate(users: list[dict]) -> dict:
        for user in users:
            if user.get("username") == username:
                return user
        new_user = {
            "id": users_store.new_id(),
            "username": username,
            "role": role,
            "status": users_store.STATUS_ACTIVE,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": None,
            "source": "pam_auto_register",
        }
        users.append(new_user)
        logger.info("Auto-registered user %s with role %s", username, role)
        return new_user

    return users_store.update(_mutate)


def update_last_login(username: str) -> None:
    """Update the last_login timestamp for a user in users.json."""

    def _mutate(users: list[dict]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        for user in users:
            if user.get("username") == username:
                user["last_login"] = now_iso
                break

    users_store.update(_mutate)
