"""WebSocket authentication helper mirroring HTTP middleware checks.

Provides authorize_ws_token which verifies JWT signature+exp, then checks
account active status, token epoch revocation, current role and per-session
revocation (jti). This mirrors the checks performed in backend/main.py
auth_middleware so that revoked/deactivated accounts cannot keep WebSocket
sessions alive.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Optional

from fastapi import WebSocket

from backend.config import settings
from backend.services import users_store, session_service

logger = logging.getLogger("ethos-nas.services.ws_auth")

CLOSE_UNAUTHORISED = 4001
CLOSE_FORBIDDEN = 4003


def _verify_token(token: str) -> Optional[dict]:
    """Verify the HS256 JWT signature and expiry (same format as auth router)."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header, payload, sig = parts
        expected_sig = (
            base64.urlsafe_b64encode(
                hmac.new(
                    settings.JWT_SECRET.encode(),
                    f"{header}.{payload}".encode(),
                    hashlib.sha256,
                ).digest()
            )
            .decode()
            .rstrip("=")
        )
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padding = 4 - len(payload) % 4
        decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * padding))
        if decoded.get("exp", 0) < int(time.time()):
            return None
        return decoded
    except Exception:
        logger.debug("WS auth token verification failed", exc_info=True)
        return None


def _extract_token(websocket: WebSocket) -> str:
    token = websocket.query_params.get("token", "") or ""
    if not token:
        token = (websocket.cookies.get("ethos_token") or "").strip()
    return token


async def authorize_ws_token(websocket: WebSocket, required_role: Optional[str] = None) -> Optional[dict]:
    """Verify WS token with full account/session checks.

    Returns payload dict on success, or closes the socket and returns None.
    Close codes:
      4001 – authentication required / account disabled / epoch mismatch / session revoked
      4003 – role insufficient
    """
    token = _extract_token(websocket)
    if not token:
        await websocket.close(code=CLOSE_UNAUTHORISED, reason="Authentication required")
        return None

    payload = _verify_token(token)
    if not payload:
        await websocket.close(code=CLOSE_UNAUTHORISED, reason="Authentication required")
        return None

    username = str(payload.get("username") or "")
    # Account-level checks (active, epoch, role refresh)
    record = users_store.find_username(username)
    if record is not None:
        if not users_store.is_active(record):
            logger.info("WS auth rejected: account disabled for %s", username)
            await websocket.close(code=CLOSE_UNAUTHORISED, reason="Account disabled")
            return None
        try:
            token_epoch = int(payload.get("e") or 0)
        except (TypeError, ValueError):
            token_epoch = 0
        if token_epoch != users_store.token_epoch_of(record):
            logger.info(
                "WS auth rejected: epoch mismatch for %s (token %d != current %d)",
                username,
                token_epoch,
                users_store.token_epoch_of(record),
            )
            await websocket.close(code=CLOSE_UNAUTHORISED, reason="Session revoked")
            return None
        # Refresh role/sub from the live record
        payload = dict(payload)
        payload["role"] = str(record.get("role") or "user")
        payload["sub"] = str(record.get("id") or payload.get("sub") or "")

    # Per-session revocation
    jti = str(payload.get("jti") or "")
    if jti:
        if session_service.is_revoked(jti):
            logger.info("WS auth rejected: session revoked %s… for %s", jti[:8], username)
            await websocket.close(code=CLOSE_UNAUTHORISED, reason="Session revoked")
            return None
        # Touch to update last_seen
        try:
            session_service.touch(jti)
        except Exception:
            logger.debug("WS auth touch failed for %s", jti, exc_info=True)

    # Role enforcement
    if required_role:
        current_role = str(payload.get("role") or "user")
        if current_role != required_role:
            logger.warning("WS auth denied for non-%s user %s", required_role, username)
            await websocket.close(code=CLOSE_FORBIDDEN, reason=f"{required_role} access required")
            return None

    return payload
