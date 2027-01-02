"""WebAuthn / Passkeys router.

Endpoints:
POST /api/auth/webauthn/register/start
POST /api/auth/webauthn/register/finish
POST /api/auth/webauthn/auth/start
POST /api/auth/webauthn/auth/finish
GET  /api/auth/webauthn/credentials
DELETE /api/auth/webauthn/credentials/{id}
GET  /api/auth/webauthn/status
"""

import logging
from fastapi import APIRouter, HTTPException, Header, Request

logger = logging.getLogger("ethos-nas.routers.webauthn")
from pydantic import BaseModel

from backend.services import webauthn_service, audit_service

router = APIRouter()


class _RegisterStartResponse(BaseModel):
    challenge: str
    rp: dict
    user: dict
    pubKeyCredParams: list[dict]


class _RegisterFinishRequest(BaseModel):
    credential_id: str
    public_key: str
    attestation_object: str
    client_data_json: str


class _AuthStartResponse(BaseModel):
    challenge: str
    rpId: str


class _AuthFinishRequest(BaseModel):
    credential_id: str
    authenticator_data: str
    signature: str
    client_data_json: str


def _current_username(authorization: str) -> str:
    from backend.routers.auth import _verify_token

    payload = _verify_token(authorization.removeprefix("Bearer ").strip())
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return str(payload["username"])


@router.get("/status")
async def status(authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    return {"username": username, **webauthn_service.status(username)}


@router.post("/register/start")
async def register_start(request: Request, authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    data = webauthn_service.begin_registration(username)
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown account")
    audit_service.record(
        "webauthn_register_start",
        user=username,
        target="auth",
        detail="challenge_issued",
        ip=request.client.host if request.client else "unknown",
    )
    return data


@router.post("/register/finish")
async def register_finish(
    req: _RegisterFinishRequest, request: Request, authorization: str = Header(default="")
) -> dict:
    username = _current_username(authorization)
    ok = webauthn_service.finish_registration(
        username,
        req.credential_id,
        req.public_key,
        req.attestation_object,
        req.client_data_json,
    )
    if not ok:
        raise HTTPException(status_code=400, detail="Registration failed")
    return {"ok": True, "message": "Passkey registered"}


@router.post("/auth/start")
async def auth_start(request: Request, authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    data = webauthn_service.begin_authentication(username)
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown account")
    audit_service.record(
        "webauthn_auth_start",
        user=username,
        target="auth",
        detail="challenge_issued",
        ip=request.client.host if request.client else "unknown",
    )
    return data


@router.post("/auth/finish")
async def auth_finish(req: _AuthFinishRequest, request: Request, authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    ok, reason = webauthn_service.finish_authentication(
        username,
        req.credential_id,
        req.authenticator_data,
        req.signature,
        req.client_data_json,
    )
    if not ok:
        raise HTTPException(status_code=401, detail=f"Authentication failed: {reason}")
    return {"ok": True, "message": "Passkey authentication successful"}


@router.get("/credentials")
async def list_credentials(authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    creds = webauthn_service.list_credentials(username)
    return {"username": username, "credentials": creds}


@router.delete("/credentials/{cred_id}")
async def revoke_credential(cred_id: str, request: Request, authorization: str = Header(default="")) -> dict:
    username = _current_username(authorization)
    ok = webauthn_service.revoke_credential(username, cred_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Credential not found")
    audit_service.record(
        "webauthn_revoke",
        user=username,
        target="auth",
        detail=cred_id,
        ip=request.client.host if request.client else "unknown",
    )
    return {"ok": True}


@router.post("/policy/require")
async def set_policy_require(req: dict, request: Request, authorization: str = Header(default="")) -> dict:
    # Admin only – reuse require_admin from auth router
    # Check role from registry (middleware-populated current_user)
    user = getattr(request.state, "current_user", None)
    if not user or str(user.get("role") or "") != "admin":
        raise HTTPException(status_code=403, detail="Admin required")
    target_user = req.get("username")
    require = bool(req.get("require"))
    if not target_user:
        raise HTTPException(status_code=400, detail="username required")
    webauthn_service.set_policy_require(target_user, require)
    return {"ok": True, "username": target_user, "require": require}
