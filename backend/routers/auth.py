"""EthOS NAS — Auth & User Management Router

Authenticates users against Linux PAM (/etc/pam.d/login). No passwords stored locally.

REST:
- POST /api/auth/login  — login with Linux credentials, returns JWT token
- GET  /api/auth/me     — current user (requires Bearer token)
- GET  /api/users       — list users (admin only)
"""

import asyncio
import hashlib
import hmac
import json
import logging
import threading
import time
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.config import settings
from backend.routers.auth_pam import (
    pam_authenticate,
    seed_admin_from_system,
    ensure_user_registered,
    update_last_login,
    ensure_api_key,
    find_user_by_api_key,
    regenerate_api_key,
)
from backend.services import (
    api_keys_service,
    audit_service,
    login_guard,
    password_policy,
    session_service,
    totp_policy_service,
    totp_service,
    user_accounts,
    users_store,
    webauthn_service,
)

logger = logging.getLogger("ethos-nas.routers.auth")
router = APIRouter()

# Self-service password changes: at most 5 wrong current passwords per 10 min.
_PASSWORD_FAILURES: dict[str, list[float]] = {}
_PASSWORD_LOCK = threading.Lock()
_PASSWORD_WINDOW_SECONDS = 600
_PASSWORD_MAX_FAILURES = 5

# Request-time brute-force throttle for POST /api/auth/login (audit S1).
# The autoban service is the second layer (firewall bans after a background
# sweep); this one stops an online guesser at the door: 10 failed password
# logins per address and 5 per username per window. A success clears both.
_LOGIN_WINDOW_SECONDS = 600
_LOGIN_MAX_PER_IP = 10
_LOGIN_MAX_PER_USER = 5
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


def _login_limited(client_ip: str, username: str) -> bool:
    """True when either the address or the username bucket is saturated."""
    now = time.monotonic()
    with _LOGIN_LOCK:
        for key in (f"ip:{client_ip}", f"user:{username.lower()}"):
            recent = [t for t in _LOGIN_ATTEMPTS.get(key, []) if now - t < _LOGIN_WINDOW_SECONDS]
            _LOGIN_ATTEMPTS[key] = recent
            limit = _LOGIN_MAX_PER_IP if key.startswith("ip:") else _LOGIN_MAX_PER_USER
            if len(recent) >= limit:
                return True
    return False


def _login_record_failure(client_ip: str, username: str) -> None:
    now = time.monotonic()
    with _LOGIN_LOCK:
        for key in (f"ip:{client_ip}", f"user:{username.lower()}"):
            _LOGIN_ATTEMPTS.setdefault(key, []).append(now)


def _login_clear(client_ip: str, username: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_ATTEMPTS.pop(f"ip:{client_ip}", None)
        _LOGIN_ATTEMPTS.pop(f"user:{username.lower()}", None)


def require_admin(request: Request) -> dict:
    """Dependency: allow only authenticated users whose role is `admin`.

    Attach per route with `dependencies=[Depends(require_admin)]`, or per router
    with `APIRouter(dependencies=[Depends(require_admin)])`. The auth middleware
    in main.py populates `request.state.current_user`.
    """
    user = getattr(request.state, "current_user", None) or {}
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if str(user.get("role") or "user") != "admin":
        logger.warning(
            "Admin access denied for %s on %s %s", user.get("username", "?"), request.method, request.url.path
        )
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def require_role(*roles: str):
    """Dependency factory for endpoints restricted to a set of roles."""
    allowed = {r.lower() for r in roles} or {"admin"}

    def _dependency(request: Request) -> dict:
        user = getattr(request.state, "current_user", None) or {}
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if str(user.get("role") or "user").lower() not in allowed:
            logger.warning(
                "Access denied for %s on %s %s (needs %s)",
                user.get("username", "?"),
                request.method,
                request.url.path,
                ", ".join(sorted(allowed)),
            )
            raise HTTPException(
                status_code=403,
                detail=f"{', '.join(sorted(allowed)).title()} access required",
            )
        return user

    return _dependency


# ── JWT (custom HMAC-SHA256) ─────────────────────────────────────────────────

import base64 as _b64


def _b64url(data: bytes) -> str:
    return _b64.urlsafe_b64encode(data).decode().rstrip("=")


def _create_token(user_id: str, username: str, role: str, epoch: int = 0, jti: Optional[str] = None) -> str:
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url(
        json.dumps(
            {
                "sub": user_id,
                "username": username,
                "role": role,
                # Token epoch (audit S8): the auth middleware rejects tokens
                # whose `e` claim no longer matches the account's current
                # token_epoch, giving password-change / key-regenerate /
                # revoke-sessions a real invalidation path without a session
                # store. Tokens issued before this claim existed carry 0.
                "e": int(epoch or 0),
                # Stable session id (#187): the per-session revocation layer
                # keys its registry on this claim. Login paths mint it via
                # _mint_session_token so the record and the token agree.
                "jti": jti or uuid.uuid4().hex,
                "exp": int(time.time()) + settings.JWT_EXPIRY_HOURS * 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64url(
        hmac.new(
            settings.JWT_SECRET.encode(),
            f"{header}.{payload}".encode(),
            hashlib.sha256,
        ).digest()
    )
    return f"{header}.{payload}.{sig}"


def _mint_session_token(user: dict, request: Request) -> str:
    """Mint a JWT for *user* and record it as an active session (#187).

    Every login path goes through here so the registry and the token always
    agree on the ``jti``. Device metadata is the truncated User-Agent; the IP
    comes from the connection. Never logs token material.
    """
    jti = uuid.uuid4().hex
    token = _create_token(
        user["id"],
        user["username"],
        user.get("role", "user"),
        users_store.token_epoch_of(user),
        jti=jti,
    )
    session_service.register(
        jti,
        str(user.get("id") or ""),
        str(user["username"]),
        device=request.headers.get("user-agent", "")[:160],
        ip=request.client.host if request.client else "",
    )
    return token


def _verify_token(token: str) -> Optional[dict]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header, payload, sig = parts
        expected_sig = _b64url(
            hmac.new(
                settings.JWT_SECRET.encode(),
                f"{header}.{payload}".encode(),
                hashlib.sha256,
            ).digest()
        )
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padding = 4 - len(payload) % 4
        decoded = json.loads(_b64.urlsafe_b64decode(payload + "=" * padding))
        if decoded.get("exp", 0) < int(time.time()):
            return None
        return decoded
    except Exception:
        return None


# ── Endpoints ────────────────────────────────────────────────────────────────


class _LoginRequest(BaseModel):
    username: str = ""
    password: str = ""
    api_key: str = ""  # alternative to username/password (EthOS Photos app)
    totp: str = ""  # second factor: 6-digit TOTP code or a recovery code (#188)
    model_config = {"extra": "forbid"}


AUTH_COOKIE = "ethos_token"


def _auth_response(token: str, user_info: dict) -> JSONResponse:
    """Login result as JSON **plus** the named session cookie (audit S9).

    The cookie lets browser navigations (media, downloads, WebSockets opened
    by the page itself) authenticate without putting the token in a URL; the
    middleware matches it by name, never by value shape.
    """
    response = JSONResponse({"token": token, "user": user_info})
    response.set_cookie(
        AUTH_COOKIE,
        token,
        max_age=settings.JWT_EXPIRY_HOURS * 3600,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


def _totp_gate(client_ip: str, username: str, code: str) -> Optional[JSONResponse]:
    """Second factor for password logins (#188).

    Returns ``None`` when the account has no TOTP enabled or the supplied code
    verifies (TOTP or an unused recovery code). Otherwise raises 401 — with
    ``totp_required`` in the body when no code was supplied yet, so the login
    overlay can reveal the second-factor field. Wrong codes count against the
    login throttle; secrets/codes are never logged.
    """
    if not totp_service.status(username).get("enabled"):
        return None
    ok, _how = totp_service.check_login_factor(username, code)
    if ok:
        return None
    if str(code or "").strip():
        # Wrong/expired code — count it against the login throttle.
        _login_record_failure(client_ip, username)
        logger.warning("TOTP verification failed for user %s", username)
        audit_service.record("login_failed", user=username, target="session", detail="invalid totp", ip=client_ip)
        raise HTTPException(status_code=401, detail="Invalid two-factor code")
    # Password was correct but no code supplied yet — ask for it.
    return JSONResponse(
        status_code=401,
        content={"detail": "Two-factor code required", "totp_required": True},
    )


@router.post("/login")
async def login(req: _LoginRequest, request: Request) -> JSONResponse:
    """Authenticate and issue a JWT.

    Two modes:
      • username + password — validated against Linux PAM. Seeds admin from
        system on first boot; auto-registers new users in users.json.
      • api_key — looked up in users.json (no PAM). Used by the EthOS
        Photos Android app; the key is generated per user automatically.
    """
    if req.api_key:
        user = find_user_by_api_key(req.api_key)
        if not user:
            logger.warning("Login failed: unknown API key")
            raise HTTPException(status_code=401, detail="Invalid API key")
        if not users_store.is_active(user):
            logger.warning("Login refused for %s: account is %s", user.get("username"), users_store.status_of(user))
            raise HTTPException(status_code=403, detail="Account is disabled")
        token = _mint_session_token(user, request)
        logger.info("User %s logged in via API key", user["username"])
        audit_service.record(
            "login",
            user=user["username"],
            target="session",
            detail="api-key",
            ip=request.client.host if request.client else "unknown",
        )
        return _auth_response(
            token,
            {
                "id": user["id"],
                "username": user["username"],
                "role": user.get("role", "user"),
            },
        )

    if not req.username or not req.password:
        raise HTTPException(status_code=400, detail="Username and password are required")

    client_ip = request.client.host if request.client else "unknown"
    # Secure SignIn (#453): allowlisted addresses are trusted (DSM-style) and
    # skip both guard layers; every other address first passes the persistent
    # login guard (escalating temporary blocks), then the in-memory throttle.
    trusted = login_guard.is_allowlisted(client_ip)
    if not trusted:
        blocked = login_guard.check(client_ip)
        if blocked is not None:
            logger.warning("Login refused for %s from blocked IP %s", req.username, client_ip)
            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many failed attempts — this address is temporarily blocked, "
                    f"try again in {max(1, blocked['remaining_seconds'] // 60)} minutes"
                ),
            )
        if _login_limited(client_ip, req.username):
            logger.warning("Login throttled for %s from %s", req.username, client_ip)
            raise HTTPException(
                status_code=429,
                detail="Too many failed attempts — wait a few minutes and try again",
            )

    # Per-account lockout (#711)
    locked, remaining = password_policy.is_locked(req.username)
    if locked:
        logger.warning("Login refused for %s: account locked (%d s remaining)", req.username, remaining or 0)
        raise HTTPException(
            status_code=429,
            detail=f"Account temporarily locked — try again in {max(1, (remaining or 0) // 60)} minutes",
        )

    # Seed admin from system on first boot (users.json absent)
    seed_admin_from_system()

    # PAM is synchronous (pam_unix hashing, optional network modules) — run it on
    # a worker thread so a slow or flooded login cannot stall the event loop.
    if not await asyncio.to_thread(pam_authenticate, req.username, req.password):
        _login_record_failure(client_ip, req.username)
        if not trusted:
            login_guard.record_failure(client_ip, req.username)
        password_policy.record_login_failure(req.username)
        logger.warning("PAM authentication failed for user %s", req.username)
        # Audit trail (#147): never record the password itself.
        audit_service.record(
            "login_failed", user=req.username, target="session", detail="invalid password", ip=client_ip
        )
        raise HTTPException(status_code=401, detail="Invalid credentials")
    # NOTE: the throttle buckets are cleared only after the *full* login
    # succeeds (below, after the TOTP gate) — clearing here would let wrong
    # second-factor codes reset the counter on every attempt (#188).

    # Check existing registration in the account store.
    users_data = users_store.load()

    user = next((u for u in users_data if u.get("username") == req.username), None)
    if user is not None and not users_store.is_active(user):
        logger.warning("Login refused for %s: account is %s", req.username, users_store.status_of(user))
        raise HTTPException(status_code=403, detail="Account is disabled")
    if not user:
        # Auto-register new PAM-validated Linux user with "user" role
        user = ensure_user_registered(req.username, "user")
    else:
        logger.info("User %s already registered", req.username)

    # Password expiration (#711)
    if password_policy.is_expired(req.username):
        logger.warning("Login refused for %s: password expired", req.username)
        audit_service.record(
            "login_failed", user=req.username, target="session", detail="password_expired", ip=client_ip
        )
        raise HTTPException(status_code=403, detail="Password expired — please change it")

    # Password force change (#711)
    user_record = users_store.find_username(req.username)
    if user_record and user_record.get("password_force_change"):
        logger.warning("Login refused for %s: password force change required", req.username)
        audit_service.record(
            "login_failed", user=req.username, target="session", detail="password_force_change", ip=client_ip
        )
        raise HTTPException(status_code=403, detail="Password change required — please update your password")

    # TOTP policy enforcement (#707): mandatory 2FA per role/group with grace period
    policy_required = totp_policy_service.is_totp_required(req.username)
    if policy_required:
        totp_enabled = totp_service.status(req.username).get("enabled")
        if not totp_enabled:
            allowed, reason = totp_policy_service.enforce_login(req.username)
            if reason == "required":
                logger.warning("Login blocked for %s: TOTP required by policy and grace expired", req.username)
                audit_service.record(
                    "login_failed", user=req.username, target="session", detail="totp_policy_required", ip=client_ip
                )
                raise HTTPException(status_code=401, detail="Two-factor authentication required for this account")
            # grace active: allow login without TOTP, but remind if close to expiry
            if totp_policy_service.should_remind(req.username):
                totp_policy_service.record_reminder(req.username)
                logger.info("TOTP grace reminder for %s", req.username)
                # emit notification (best effort)
                try:
                    from backend.services import notifications_service

                    notifications_service.emit_event(
                        "totp_grace_reminder",
                        title="2FA required",
                        message=f"Enable TOTP for account {req.username} before grace expires",
                        source="auth",
                        users=[req.username],
                    )
                except Exception:
                    logger.debug("Could not emit TOTP grace reminder", exc_info=True)
            # skip TOTP code check during grace
            gate = None
        else:
            gate = _totp_gate(client_ip, req.username, req.totp)
    else:
        # Second factor (#188): when the account has TOTP enabled, a valid current
        # code (or an unused recovery code) is required on top of the PAM password.
        # API-key logins are unaffected — the key is itself a high-entropy secret.
        gate = _totp_gate(client_ip, req.username, req.totp)

    if gate is not None:
        return gate
    # WebAuthn policy enforcement: require passkey if policy flag is set
    webauthn_status = webauthn_service.status(req.username)
    if webauthn_status.get("policy_require"):
        if not webauthn_status.get("enabled") or webauthn_status.get("credentials_count", 0) == 0:
            logger.warning("Login blocked for %s: WebAuthn required by policy but no credentials", req.username)
            audit_service.record(
                "login_failed", user=req.username, target="session", detail="webauthn_policy_required", ip=client_ip
            )
            raise HTTPException(status_code=401, detail="WebAuthn authentication required for this account")
    # Full login succeeded (password + second factor when enabled) — clear the
    # brute-force buckets for this identity (audit S1).
    _login_clear(client_ip, req.username)
    login_guard.record_success(client_ip, req.username)
    password_policy.record_login_success(req.username)
    audit_service.record("login", user=req.username, target="session", detail="password", ip=client_ip)

    update_last_login(req.username)
    # Make sure the per-user API key exists so it can be copied from Settings.
    ensure_api_key(req.username)
    token = _mint_session_token(user, request)
    return _auth_response(
        token,
        {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
        },
    )


@router.get("/me")
async def get_me(request: Request, authorization: str = Header(default="")) -> dict:
    """Return the authenticated user's profile."""
    token = authorization.removeprefix("Bearer ").strip()
    payload = _verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    # Use role from registry (middleware-populated current_user) to reflect
    # immediate role changes; fallback to token payload if state missing.
    user_state = getattr(request.state, "current_user", None)
    if user_state:
        role = str(user_state.get("role") or payload.get("role"))
        username = str(user_state.get("username") or payload.get("username"))
        sub = str(user_state.get("sub") or payload.get("sub"))
    else:
        role = payload.get("role")
        username = payload.get("username")
        sub = payload.get("sub")
    return {"id": sub, "username": username, "role": role}


@router.get("/api-key")
async def get_api_key(authorization: str = Header(default="")) -> dict:
    """Return the current user's API key (generated automatically if missing).

    The EthOS Photos Android app can log in with this key instead of an
    password. Copy it from Settings → Security on the NAS web UI.
    """
    token = authorization.removeprefix("Bearer ").strip()
    payload = _verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    username = payload["username"]
    key = ensure_api_key(username)
    return {"username": username, "api_key": key}


@router.post("/api-key/regenerate")
async def regen_api_key(authorization: str = Header(default="")) -> dict:
    """Replace the current user's API key with a fresh one.

    The old key stops working immediately (e.g. after a phone is lost). The
    token epoch is bumped too, so every JWT issued before the rotation is
    revoked as well — a lost device should not keep a session alive either
    (audit S8).
    """
    token = authorization.removeprefix("Bearer ").strip()
    payload = _verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    username = payload["username"]
    key = regenerate_api_key(username)
    users_store.bump_token_epoch(username)
    return {"username": username, "api_key": key}


class _CreateKeyRequest(BaseModel):
    name: str = ""  # display label shown in Settings (1–64 chars)
    model_config = {"extra": "forbid"}


def _current_username(authorization: str) -> str:
    """Username from a Bearer JWT, or 401 when the token is invalid."""
    payload = _verify_token(authorization.removeprefix("Bearer ").strip())
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return str(payload["username"])


@router.get("/keys")
async def list_api_keys(authorization: str = Header(default="")) -> dict:
    """List the current user's API keys (#189) — metadata only, never values.

    Revoked keys stay visible (with ``revoked_at``) so the user can see what
    was retired; each entry carries a 4-char hint instead of the secret.
    """
    username = _current_username(authorization)
    return {"username": username, "keys": api_keys_service.list_keys(username)}


@router.post("/keys", status_code=201)
async def create_api_key(req: _CreateKeyRequest, request: Request, authorization: str = Header(default="")) -> dict:
    """Create a named API key; the value is returned exactly once (#189).

    The secret is never stored in any log and never listed again afterwards —
    copy it now (hard rule: no secrets in logs).
    """
    username = _current_username(authorization)
    created = api_keys_service.create_key(username, req.name)
    if created is None:
        raise HTTPException(
            status_code=409,
            detail=f"Key limit reached ({api_keys_service.MAX_KEYS_PER_USER} active keys) or unknown account",
        )
    audit_service.record(
        "api_key_create",
        user=username,
        target="session",
        detail=str(created["entry"].get("name"))[: api_keys_service.NAME_MAX_LEN],
        ip=request.client.host if request.client else "unknown",
    )
    return {"id": created["entry"]["id"], "name": created["entry"]["name"], "api_key": created["value"]}


@router.post("/keys/{key_id}/revoke")
async def revoke_api_key(key_id: str, request: Request, authorization: str = Header(default="")) -> dict:
    """Revoke one API key by id — it stops authenticating immediately (#189)."""
    username = _current_username(authorization)
    if not api_keys_service.revoke_key(username, key_id):
        raise HTTPException(status_code=404, detail="API key not found")
    audit_service.record(
        "api_key_revoke",
        user=username,
        target="session",
        detail=key_id[:64],
        ip=request.client.host if request.client else "unknown",
    )
    return {"ok": True}


@router.get("/users")
async def list_users(request: Request) -> dict:
    """List all users (admin only).

    Compatibility alias — the canonical route is GET /api/users (routers/users.py).
    """
    caller = getattr(request.state, "current_user", None) or {}
    if caller.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    accounts = user_accounts.list_accounts(include_deleted=False)
    safe = [
        {
            "id": u.get("id"),
            "username": u.get("username"),
            "role": u.get("role") or "user",
            "status": u.get("status"),
            "created_at": u.get("created_at"),
            "last_login": u.get("last_login"),
        }
        for u in accounts["users"]
    ]
    return {"users": safe, "total": len(safe)}


class _PasswordChangeRequest(BaseModel):
    current_password: str = ""
    new_password: str = ""
    model_config = {"extra": "forbid"}


@router.post("/password")
async def change_password(req: _PasswordChangeRequest, request: Request) -> dict:
    """Change the caller's own password after re-verifying it against PAM."""
    caller = getattr(request.state, "current_user", None) or {}
    username = str(caller.get("username") or "")
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")

    now = time.time()
    with _PASSWORD_LOCK:
        attempts = [t for t in _PASSWORD_FAILURES.get(username, []) if now - t < _PASSWORD_WINDOW_SECONDS]
        _PASSWORD_FAILURES[username] = attempts
        if len(attempts) >= _PASSWORD_MAX_FAILURES:
            raise HTTPException(status_code=429, detail="Too many attempts; try again in a few minutes")

    # Off the event loop like the login path (audit S2).
    if not await asyncio.to_thread(pam_authenticate, username, req.current_password):
        with _PASSWORD_LOCK:
            _PASSWORD_FAILURES.setdefault(username, []).append(now)
        logger.warning("Password change rejected for %s: wrong current password", username)
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    try:
        result = user_accounts.set_password(username, req.new_password, actor=username)
    except user_accounts.UserPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except user_accounts.UserAccountUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except user_accounts.UserAccountError as exc:
        logger.error("Password change failed for %s", username, exc_info=True)
        raise HTTPException(status_code=500, detail="Password change failed") from None

    with _PASSWORD_LOCK:
        _PASSWORD_FAILURES.pop(username, None)
    # A password change revokes every previously issued token (audit S8): the
    # caller must log in again with the new credentials.
    users_store.bump_token_epoch(username)

    # Clear force-change flag if set
    def _clear_force(users):
        for u in users:
            if u.get("username") == username:
                u.pop("password_force_change", None)
                return u

    users_store.update(_clear_force)
    logger.info("User %s changed their password", username)
    return dict(result, ok=True)


@router.post("/logout")
def logout() -> JSONResponse:
    """Clear the session cookie. Other devices/sessions are unaffected; use
    password change or API-key regeneration to revoke those (audit S8/S9).
    """
    response = JSONResponse({"ok": True})
    response.delete_cookie(AUTH_COOKIE, path="/")
    return response


# ── Active sessions (#187) ────────────────────────────────────────────────


def _current_payload(authorization: str) -> dict:
    """Full JWT payload of the caller, or 401 when the token is invalid."""
    payload = _verify_token(authorization.removeprefix("Bearer ").strip())
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


@router.get("/sessions")
async def list_sessions(authorization: str = Header(default="")) -> dict:
    """List the caller's active sessions with device + last-seen (#187).

    The caller's own session is flagged ``current`` so Settings can label it.
    Only metadata is exposed — never any token material.
    """
    payload = _current_payload(authorization)
    current_jti = str(payload.get("jti") or "")
    sessions = [
        dict(entry, current=(entry["id"] == current_jti))
        for entry in session_service.list_for_user(str(payload["username"]))
    ]
    return {"sessions": sessions}


@router.delete("/sessions/{session_id}")
async def revoke_session(session_id: str, request: Request, authorization: str = Header(default="")) -> dict:
    """Revoke one session immediately (#187).

    The JWT behind it is rejected by the auth middleware from the next request
    on (401). Only the owner may revoke: an id belonging to another account —
    or an unknown id — answers 404, so the endpoint cannot probe other users'
    sessions.
    """
    payload = _current_payload(authorization)
    username = str(payload["username"])
    if not session_service.revoke(session_id, username):
        raise HTTPException(status_code=404, detail="Session not found")
    audit_service.record(
        "session_revoke",
        user=username,
        target="session",
        detail=str(session_id)[:16],
        ip=request.client.host if request.client else "unknown",
    )
    return {"ok": True, "id": session_id}


# ── TOTP two-factor enrollment (#188) ────────────────────────────────────────


class _TotpEnableRequest(BaseModel):
    code: str = ""
    model_config = {"extra": "forbid"}


class _TotpDisableRequest(BaseModel):
    password: str = ""
    model_config = {"extra": "forbid"}


@router.get("/totp/status")
async def totp_status(authorization: str = Header(default="")) -> dict:
    """Enrollment state of the caller — enabled flag + recovery codes left."""
    username = _current_username(authorization)
    return {"username": username, **totp_service.status(username)}


@router.post("/totp/enroll")
async def totp_enroll(request: Request, authorization: str = Header(default="")) -> dict:
    """Start enrollment: fresh pending secret + otpauth URI + QR (SVG).

    The account is not enabled yet — POST /api/auth/totp/enable confirms with
    a code from the authenticator app. Re-enrolling replaces the pending
    secret; an already-enabled account keeps working until it confirms a new
    enrollment or disables TOTP.
    """
    username = _current_username(authorization)
    material = totp_service.begin_enrollment(username)
    if material is None:
        raise HTTPException(status_code=404, detail="Unknown account")
    audit_service.record(
        "totp_enroll",
        user=username,
        target="session",
        detail="started",
        ip=request.client.host if request.client else "unknown",
    )
    return material


@router.post("/totp/enable")
async def totp_enable(req: _TotpEnableRequest, request: Request, authorization: str = Header(default="")) -> dict:
    """Confirm enrollment with the first authenticator code.

    On success TOTP is enabled and a fresh set of single-use recovery codes is
    returned **exactly once** (only SHA-256 hashes are stored).
    """
    username = _current_username(authorization)
    confirmed = totp_service.confirm_enrollment(username, req.code)
    if confirmed is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code — scan the QR again and retry")
    audit_service.record(
        "totp_enable",
        user=username,
        target="session",
        detail="enabled",
        ip=request.client.host if request.client else "unknown",
    )
    return {"enabled": True, "recovery_codes": confirmed["recovery_codes"]}


@router.post("/totp/disable")
async def totp_disable(req: _TotpDisableRequest, request: Request, authorization: str = Header(default="")) -> dict:
    """Turn TOTP off after re-verifying the account password against PAM.

    Shares the password-failure throttle with /api/auth/password so a guessed
    password cannot be used to strip the second factor either.
    """
    username = _current_username(authorization)

    now = time.time()
    with _PASSWORD_LOCK:
        attempts = [t for t in _PASSWORD_FAILURES.get(username, []) if now - t < _PASSWORD_WINDOW_SECONDS]
        _PASSWORD_FAILURES[username] = attempts
        if len(attempts) >= _PASSWORD_MAX_FAILURES:
            raise HTTPException(status_code=429, detail="Too many attempts; try again in a few minutes")

    if not await asyncio.to_thread(pam_authenticate, username, req.password):
        with _PASSWORD_LOCK:
            _PASSWORD_FAILURES.setdefault(username, []).append(now)
        logger.warning("TOTP disable rejected for %s: wrong password", username)
        raise HTTPException(status_code=401, detail="Password is incorrect")

    totp_service.disable(username)
    with _PASSWORD_LOCK:
        _PASSWORD_FAILURES.pop(username, None)
    audit_service.record(
        "totp_disable",
        user=username,
        target="session",
        detail="disabled",
        ip=request.client.host if request.client else "unknown",
    )
    return {"enabled": False}


class _TotpRotateRequest(BaseModel):
    password: str = ""
    model_config = {"extra": "forbid"}


@router.post("/totp/rotate-recovery")
async def totp_rotate_recovery(
    req: _TotpRotateRequest, request: Request, authorization: str = Header(default="")
) -> dict:
    """Rotate recovery codes after re-verifying password.

    Returns fresh plaintext recovery codes exactly once.
    """
    username = _current_username(authorization)

    now = time.time()
    with _PASSWORD_LOCK:
        attempts = [t for t in _PASSWORD_FAILURES.get(username, []) if now - t < _PASSWORD_WINDOW_SECONDS]
        _PASSWORD_FAILURES[username] = attempts
        if len(attempts) >= _PASSWORD_MAX_FAILURES:
            raise HTTPException(status_code=429, detail="Too many attempts; try again in a few minutes")

    if not await asyncio.to_thread(pam_authenticate, username, req.password):
        with _PASSWORD_LOCK:
            _PASSWORD_FAILURES.setdefault(username, []).append(now)
        logger.warning("TOTP recovery rotation rejected for %s: wrong password", username)
        raise HTTPException(status_code=401, detail="Password is incorrect")

    codes = totp_service.rotate_recovery_codes(username)
    if codes is None:
        raise HTTPException(status_code=400, detail="TOTP not enabled for this account")
    with _PASSWORD_LOCK:
        _PASSWORD_FAILURES.pop(username, None)
    audit_service.record(
        "totp_recovery_rotate",
        user=username,
        target="session",
        detail="rotated",
        ip=request.client.host if request.client else "unknown",
    )
    return {"recovery_codes": codes}
