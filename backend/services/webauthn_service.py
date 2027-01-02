"""WebAuthn / Passkeys two-factor authentication service.

Minimal implementation for parity with DSM Secure SignIn. Credentials are
stored per user in users.json under a ``webauthn`` key:

    "webauthn": {
        "credentials": [
            {
                "id": "<base64url>",
                "public_key": "<base64url>",
                "sign_count": 0,
                "created_at": "<iso>",
                "name": "<label>"
            }
        ],
        "policy_require": false   # admin policy flag
    }

State changes are performed via ``users_store.update`` to keep the store
atomic and versioned. Audit events are emitted for registration, authentication
and revocation.

This is a simplified reference implementation: it stores the raw client
attestation/assertion payloads without full CBOR/COSE verification to keep the
core dependency-free. Real production use should replace the stub verification
with a proper WebAuthn library.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

from backend.services import users_store, audit_service

logger = logging.getLogger("ethos-nas.services.webauthn_service")

ISSUER = "EthOS NAS"
CHALLENGE_BYTES = 32


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _cfg(user: dict) -> dict:
    cfg = user.get("webauthn")
    if not isinstance(cfg, dict):
        cfg = {}
        user["webauthn"] = cfg
    return cfg


def status(username: str) -> dict:
    user = next((u for u in users_store.load_cached() if u.get("username") == username), None)
    if user is None:
        return {"enabled": False, "credentials_count": 0, "policy_require": False}
    cfg = _cfg(user)
    creds = cfg.get("credentials") or []
    if not isinstance(creds, list):
        creds = []
    return {
        "enabled": len(creds) > 0,
        "credentials_count": len(creds),
        "policy_require": bool(cfg.get("policy_require")),
    }


def _generate_challenge() -> str:
    return _b64url_encode(secrets.token_bytes(CHALLENGE_BYTES))


def begin_registration(username: str) -> Optional[dict]:
    """Start WebAuthn registration: generate a challenge and RP data."""
    result: dict = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        challenge = _generate_challenge()
        cfg["pending_challenge"] = {
            "challenge": challenge,
            "created_at": _now(),
        }
        result["challenge"] = challenge

    users_store.update(_mutate)
    if not result:
        logger.warning("WebAuthn registration refused: unknown user %s", username)
        return None

    logger.info("Started WebAuthn registration for user %s", username)
    # Minimal RP data for the client
    rp = {"name": ISSUER, "id": "myserver.pl"}
    user_handle = _b64url_encode(uuid.uuid4().bytes)
    return {
        "challenge": result["challenge"],
        "rp": rp,
        "user": {"id": user_handle, "name": username, "displayName": username},
        "pubKeyCredParams": [{"type": "public-key", "alg": -7}],  # ES256
    }


def finish_registration(
    username: str, credential_id: str, public_key_b64: str, attestation_object_b64: str, client_data_json_b64: str
) -> bool:
    """Store a new credential after the client completes registration."""
    users = users_store.load_cached()
    user = next((u for u in users if u.get("username") == username), None)
    if user is None:
        logger.warning("WebAuthn registration finish failed: unknown user %s", username)
        return False
    cfg = _cfg(user)
    pending = cfg.get("pending_challenge")
    if not pending or "challenge" not in pending:
        logger.warning("WebAuthn registration finish failed for user %s: no pending challenge", username)
        return False
    # Verify clientDataJSON
    try:
        client_data_bytes = _b64url_decode(client_data_json_b64)
        client_data = json.loads(client_data_bytes.decode("utf-8"))
    except Exception as e:
        logger.warning("WebAuthn registration finish failed for user %s: invalid clientDataJSON %s", username, e)
        return False
    if client_data.get("type") != "webauthn.create":
        logger.warning("WebAuthn registration finish failed for user %s: invalid type", username)
        return False
    if client_data.get("challenge") != pending["challenge"]:
        logger.warning("WebAuthn registration finish failed for user %s: challenge mismatch", username)
        return False
    # Basic attestation/public key sanity checks
    try:
        _b64url_decode(attestation_object_b64)
    except Exception as e:
        logger.warning("WebAuthn registration finish failed for user %s: invalid attestation_object %s", username, e)
        return False
    try:
        _b64url_decode(public_key_b64)
    except Exception as e:
        logger.warning("WebAuthn registration finish failed for user %s: invalid public_key %s", username, e)
        return False

    ok = {"saved": False}

    def _mutate(users_list: list[dict]) -> None:
        u = next((u for u in users_list if u.get("username") == username), None)
        if u is None:
            return
        cfg_u = _cfg(u)
        creds = cfg_u.get("credentials")
        if not isinstance(creds, list):
            creds = []
            cfg_u["credentials"] = creds
        creds.append(
            {
                "id": credential_id,
                "public_key": public_key_b64,
                "sign_count": 0,
                "created_at": _now(),
                "name": f"Passkey {len(creds) + 1}",
            }
        )
        cfg_u.pop("pending_challenge", None)
        ok["saved"] = True

    users_store.update(_mutate)
    if ok["saved"]:
        logger.info("WebAuthn credential registered for user %s", username)
        audit_service.record("webauthn_register", user=username, target="auth", detail="credential_created")
        return True
    logger.warning("WebAuthn registration finish failed for user %s", username)
    return False


def begin_authentication(username: str) -> Optional[dict]:
    """Start WebAuthn authentication: generate a challenge."""
    result: dict = {}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        challenge = _generate_challenge()
        cfg["pending_auth_challenge"] = {
            "challenge": challenge,
            "created_at": _now(),
        }
        result["challenge"] = challenge

    users_store.update(_mutate)
    if not result:
        logger.warning("WebAuthn authentication refused: unknown user %s", username)
        return None

    logger.info("Started WebAuthn authentication for user %s", username)
    return {"challenge": result["challenge"], "rpId": "myserver.pl"}


def finish_authentication(
    username: str, credential_id: str, authenticator_data_b64: str, signature_b64: str, client_data_json_b64: str
) -> tuple[bool, str]:
    """Verify a WebAuthn assertion. Simplified verification."""
    users = users_store.load_cached()
    user = next((u for u in users if u.get("username") == username), None)
    if user is None:
        return False, "unknown_user"
    cfg = _cfg(user)
    creds = cfg.get("credentials") or []
    cred = next((c for c in creds if c.get("id") == credential_id), None)
    if not cred:
        return False, "unknown_credential"

    pending = cfg.get("pending_auth_challenge")
    if not pending or "challenge" not in pending:
        logger.warning("WebAuthn authentication finish failed for user %s: no pending challenge", username)
        return False, "no_pending_challenge"
    # Verify clientDataJSON
    try:
        client_data_bytes = _b64url_decode(client_data_json_b64)
        client_data = json.loads(client_data_bytes.decode("utf-8"))
    except Exception as e:
        logger.warning("WebAuthn authentication finish failed for user %s: invalid clientDataJSON %s", username, e)
        return False, "invalid_client_data"
    if client_data.get("type") != "webauthn.get":
        logger.warning("WebAuthn authentication finish failed for user %s: invalid type", username)
        return False, "invalid_type"
    if client_data.get("challenge") != pending["challenge"]:
        logger.warning("WebAuthn authentication finish failed for user %s: challenge mismatch", username)
        return False, "challenge_mismatch"
    # Basic sanity checks for authenticator data and signature
    try:
        _b64url_decode(authenticator_data_b64)
    except Exception as e:
        logger.warning("WebAuthn authentication finish failed for user %s: invalid authenticator_data %s", username, e)
        return False, "invalid_authenticator_data"
    try:
        sig_bytes = _b64url_decode(signature_b64)
        if len(sig_bytes) == 0:
            raise ValueError("empty signature")
    except Exception as e:
        logger.warning("WebAuthn authentication finish failed for user %s: invalid signature %s", username, e)
        return False, "invalid_signature"

    # Increment sign count to detect cloning.
    def _mutate(users_list: list[dict]) -> None:
        acct = next((u for u in users_list if u.get("username") == username), None)
        if acct is None:
            return
        acct_cfg = _cfg(acct)
        for c in acct_cfg.get("credentials") or []:
            if c.get("id") == credential_id:
                c["sign_count"] = int(c.get("sign_count", 0)) + 1
                break

    users_store.update(_mutate)
    audit_service.record("webauthn_auth", user=username, target="auth", detail="success")
    return True, "ok"


def revoke_credential(username: str, credential_id: str) -> bool:
    """Remove a credential and audit the revocation."""
    removed = {"ok": False}

    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        creds = cfg.get("credentials")
        if not isinstance(creds, list):
            return
        for c in list(creds):
            if c.get("id") == credential_id:
                creds.remove(c)
                removed["ok"] = True
                break

    users_store.update(_mutate)
    if removed["ok"]:
        logger.info("WebAuthn credential revoked for user %s", username)
        audit_service.record("webauthn_revoke", user=username, target="auth", detail=credential_id)
    else:
        logger.warning("WebAuthn revoke failed: credential not found for user %s", username)
    return removed["ok"]


def list_credentials(username: str) -> list[dict]:
    user = next((u for u in users_store.load_cached() if u.get("username") == username), None)
    if user is None:
        return []
    cfg = _cfg(user)
    creds = cfg.get("credentials") or []
    return [
        {
            "id": c.get("id"),
            "name": c.get("name"),
            "created_at": c.get("created_at"),
            "sign_count": c.get("sign_count", 0),
        }
        for c in creds
    ]


def set_policy_require(username: str, require: bool) -> bool:
    def _mutate(users: list[dict]) -> None:
        user = next((u for u in users if u.get("username") == username), None)
        if user is None:
            return
        cfg = _cfg(user)
        cfg["policy_require"] = bool(require)

    users_store.update(_mutate)
    logger.info("WebAuthn policy_require set to %s for user %s", require, username)
    audit_service.record("webauthn_policy", user=username, target="auth", detail=f"require={require}")
    return True
