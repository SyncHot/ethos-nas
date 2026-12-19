"""Per-user API key CRUD (#189).

Keys live in ``users.json`` as a per-user ``api_keys`` list, reusing the
locked/atomic/cached store from :mod:`backend.services.users_store`::

    "api_keys": [
        {"id": "<hex>", "name": "Phone", "key": "ethos_<48 hex>",
         "created_at": "<iso>", "revoked_at": null | "<iso>"},
        ...
    ]

Backward compatibility (hard requirement — EthOS Moments/Photos Android apps):
the legacy single ``api_key`` field on a user record stays valid for lookups
and is migrated lazily into the list (as a "Default" key) the first time the
CRUD service touches the account. Key values are secrets: they are returned
once at creation, never listed in full and never logged.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

from backend.services import users_store

logger = logging.getLogger("ethos-nas.services.api_keys_service")

#: Upper bound on *active* keys per account (store rule: no unbounded lists).
MAX_KEYS_PER_USER = 10
#: Maximum length of a user-supplied key name.
NAME_MAX_LEN = 64


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def generate_key() -> str:
    """Generate a new random API key (``ethos_`` + 48 hex chars).

    The shape is load-bearing: the auth middleware and the ``?token=`` query
    matcher in ``backend/main.py`` only accept keys of this exact form.
    """
    return "ethos_" + secrets.token_hex(24)


def _migrate_user_keys(user: dict) -> None:
    """Move a legacy single ``api_key`` into the ``api_keys`` list (in place).

    Idempotent. The legacy field is removed once migrated so the list is the
    single source of truth (a revoked list entry must not be shadowed by a
    stale legacy copy). Empty/invalid legacy values are simply dropped.
    """
    if not isinstance(user, dict):
        return
    keys = user.get("api_keys")
    if not isinstance(keys, list):
        keys = []
        user["api_keys"] = keys
    legacy = user.pop("api_key", None)
    if isinstance(legacy, str) and legacy.startswith("ethos_"):
        if not any(isinstance(k, dict) and k.get("key") == legacy for k in keys):
            keys.insert(
                0,
                {
                    "id": uuid.uuid4().hex,
                    "name": "Default",
                    "key": legacy,
                    "created_at": user.get("created_at") or _now(),
                    "revoked_at": None,
                },
            )


def _public_key(entry: dict) -> dict:
    """Key metadata safe to expose/list — never the key value itself."""
    key = str(entry.get("key") or "")
    return {
        "id": entry.get("id"),
        "name": entry.get("name") or "API key",
        "created_at": entry.get("created_at"),
        "revoked_at": entry.get("revoked_at"),
        "key_hint": ("…" + key[-4:]) if len(key) >= 4 else "",
    }


def _user_has_key(user: dict, api_key: str) -> bool:
    """Constant-time match of *api_key* against a user's active keys + legacy field."""
    keys = user.get("api_keys")
    if isinstance(keys, list):
        for entry in keys:
            if not isinstance(entry, dict) or entry.get("revoked_at"):
                continue
            stored = entry.get("key")
            if isinstance(stored, str) and stored and hmac.compare_digest(stored, api_key):
                return True
    legacy = user.get("api_key")
    if isinstance(legacy, str) and legacy and hmac.compare_digest(legacy, api_key):
        return True
    return False


def find_user_by_api_key(api_key: str) -> Optional[dict]:
    """Look up a registered user by API key (list incl. revoked check + legacy field)."""
    if not api_key or not isinstance(api_key, str):
        return None
    for user in users_store.load_cached():
        if _user_has_key(user, api_key):
            return user
    return None


def list_keys(username: str) -> list[dict]:
    """Return the user's keys as public metadata (migrating the legacy field first)."""
    result: dict = {"keys": []}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        _migrate_user_keys(user)
        result["keys"] = [_public_key(entry) for entry in user.get("api_keys", []) if isinstance(entry, dict)]

    users_store.update(_mutate)
    return result["keys"]


def create_key(username: str, name: str = "") -> Optional[dict]:
    """Create a named key; returns ``{"entry": <public>, "value": <key>}`` or None.

    ``value`` must be shown to the user exactly once (creation response) and
    is never persisted anywhere else nor logged. Returns ``None`` when the
    account is unknown or the active-key limit is reached.
    """
    clean_name = (name or "").strip()[:NAME_MAX_LEN] or "API key"
    result: dict = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        _migrate_user_keys(user)
        keys = user.setdefault("api_keys", [])
        active = [k for k in keys if isinstance(k, dict) and not k.get("revoked_at")]
        if len(active) >= MAX_KEYS_PER_USER:
            result["error"] = "limit"
            return
        value = generate_key()
        entry = {
            "id": uuid.uuid4().hex,
            "name": clean_name,
            "key": value,
            "created_at": _now(),
            "revoked_at": None,
        }
        keys.append(entry)
        result["entry"] = _public_key(entry)
        result["value"] = value

    users_store.update(_mutate)
    if result.get("error") == "limit":
        logger.warning("API key limit (%d) reached for user %s", MAX_KEYS_PER_USER, username)
        return None
    if not result:
        logger.warning("API key creation refused: unknown user %s", username)
        return None
    # Log metadata only — never the key value (hard rule: no secrets in logs).
    logger.info("Created API key %r for user %s (id %s)", clean_name, username, result["entry"]["id"])
    return result


def revoke_key(username: str, key_id: str) -> bool:
    """Revoke one key by id; True when a key was revoked.

    Revocation is immediate for auth: :func:`find_user_by_api_key` skips
    entries with ``revoked_at`` set, so the key gets 401 on ``/api/*`` right
    away. Other keys and JWT sessions of the account are untouched.
    """
    revoked = {"ok": False}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        _migrate_user_keys(user)
        for entry in user.get("api_keys", []):
            if isinstance(entry, dict) and entry.get("id") == key_id and not entry.get("revoked_at"):
                entry["revoked_at"] = _now()
                revoked["ok"] = True
                break

    users_store.update(_mutate)
    if revoked["ok"]:
        logger.info("Revoked API key %s of user %s", key_id, username)
    else:
        logger.warning("API key revoke failed: unknown key %s for user %s", key_id, username)
    return revoked["ok"]


def primary_key(username: str) -> Optional[str]:
    """The account's primary (first active) key value, or None when there is none."""

    def _read(users: list[dict]) -> Optional[str]:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return None
        _migrate_user_keys(user)
        for entry in user.get("api_keys", []):
            if isinstance(entry, dict) and not entry.get("revoked_at") and entry.get("key"):
                return str(entry["key"])
        return None

    # Read-only peek first (no write when nothing to migrate); fall back to a
    # mutating pass only when the legacy field is still present.
    users = users_store.load_cached()
    user = next((u for u in users if u.get("username") == username), None)
    if user is not None and "api_key" not in user and isinstance(user.get("api_keys"), list):
        for entry in user["api_keys"]:
            if isinstance(entry, dict) and not entry.get("revoked_at") and entry.get("key"):
                return str(entry["key"])
        return None
    return users_store.update(_read)


def ensure_primary_key(username: str) -> str:
    """Return the primary key, creating a "Default" one when the user has none.

    Replaces the legacy ``ensure_api_key`` behaviour (a key always exists per
    account so it can be copied from Settings / used by the Android apps).
    """
    key = primary_key(username)
    if key:
        return key
    created = create_key(username, "Default")
    if created:
        return str(created["value"])
    # Unknown user — mirror the legacy behaviour and register with a fresh key.
    value = generate_key()

    def _register(users: list[dict]) -> str:
        users.append(
            {
                "id": users_store.new_id(),
                "username": username,
                "role": "user",
                "status": users_store.STATUS_ACTIVE,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "last_login": None,
                "source": "api_key_register",
                "api_keys": [
                    {
                        "id": uuid.uuid4().hex,
                        "name": "Default",
                        "key": value,
                        "created_at": _now(),
                        "revoked_at": None,
                    }
                ],
            }
        )
        return value

    logger.info("Registered user %s with API key", username)
    return users_store.update(_register)


def regenerate_primary(username: str) -> Optional[str]:
    """Replace the primary key's value in place; other named keys stay valid.

    Legacy-compatibility alias for the old single-key ``regenerate``: the
    first key entry keeps its id/name/created_at and receives a fresh value,
    so clients holding the old primary key stop working immediately while any
    additional named keys are untouched. Returns None for unknown users.
    """

    def _mutate(users: list[dict]) -> Optional[str]:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return None
        _migrate_user_keys(user)
        keys = user.setdefault("api_keys", [])
        for entry in keys:
            if isinstance(entry, dict) and not entry.get("revoked_at"):
                entry["key"] = generate_key()
                logger.info("Regenerated primary API key for user %s (id %s)", username, entry.get("id"))
                return str(entry["key"])
        return None

    key = users_store.update(_mutate)
    # Not registered yet — register with a fresh key (legacy behaviour).
    return key or (lambda c: str(c["value"]) if c else None)(create_key(username, "Default"))
