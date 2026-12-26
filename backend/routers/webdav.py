"""EthOS NAS — WebDAV routers (#513).

Two surfaces in one module:

- ``admin_router`` (mounted at ``/api/shares/webdav``, admin-only, mounted
  **before** ``shares_router`` so ``/webdav`` is never captured by
  ``/api/shares/{name}``):
    GET    /api/shares/webdav        — list configured WebDAV shares
    POST   /api/shares/webdav        — enable {name, path}
    DELETE /api/shares/webdav/{name} — disable/remove

- ``dav_router`` (mounted at ``/dav``): the in-process DAV endpoint. It sits
  outside ``/api/*`` and authenticates with HTTP Basic → PAM itself (the JWT
  middleware deliberately skips it via a documented public *prefix*, never an
  exact ``public_paths`` entry). Every request path passes
  ``path_scope.sanitize_for`` as the authenticated identity plus a realpath
  containment check inside the enabled share.
"""

import asyncio
import base64
import logging
import os
import threading
import time
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import path_scope, users_store, webdav_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.routers.webdav")

admin_router = APIRouter(
    dependencies=[Depends(require_admin), Depends(path_scope.scope_request)],
)
dav_router = APIRouter()

_DAV_METHODS = [
    "OPTIONS",
    "HEAD",
    "GET",
    "PUT",
    "POST",
    "DELETE",
    "PROPFIND",
    "MKCOL",
    "COPY",
    "MOVE",
    "LOCK",
    "UNLOCK",
]
_SUPPORTED_ALLOW = "OPTIONS, HEAD, GET, PUT, DELETE, PROPFIND, MKCOL, COPY, MOVE"
_WWWAuthenticate = 'Basic realm="EthOS WebDAV"'

# ── Basic-auth rate limiting (pattern: routers/auth._login_limited) ─────────

_DAV_WINDOW_SECONDS = 600
_DAV_MAX_PER_IP = 10
_DAV_MAX_PER_USER = 5
_DAV_ATTEMPTS: dict[str, list[float]] = {}
_DAV_LOCK = threading.Lock()


def _dav_limited(client_ip: str, username: str) -> bool:
    """True when either the address or the username bucket is saturated."""
    now = time.monotonic()
    with _DAV_LOCK:
        for key in (f"ip:{client_ip}", f"user:{username.lower()}"):
            recent = [t for t in _DAV_ATTEMPTS.get(key, []) if now - t < _DAV_WINDOW_SECONDS]
            _DAV_ATTEMPTS[key] = recent
            limit = _DAV_MAX_PER_IP if key.startswith("ip:") else _DAV_MAX_PER_USER
            if len(recent) >= limit:
                return True
    return False


def _dav_record_failure(client_ip: str, username: str) -> None:
    now = time.monotonic()
    with _DAV_LOCK:
        for key in (f"ip:{client_ip}", f"user:{username.lower()}"):
            _DAV_ATTEMPTS.setdefault(key, []).append(now)


def _dav_clear(client_ip: str, username: str) -> None:
    with _DAV_LOCK:
        _DAV_ATTEMPTS.pop(f"ip:{client_ip}", None)
        _DAV_ATTEMPTS.pop(f"user:{username.lower()}", None)


def _unauthorized(detail: str = "WebDAV authentication required") -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": _WWWAuthenticate})


def _basic_identity(request: Request) -> tuple[str, str]:
    """Validate HTTP Basic credentials against PAM; return (username, role).

    Never logs the password. Disabled/unregistered accounts follow the JWT
    middleware's rule: a known-but-inactive record is rejected; an unknown
    PAM-authenticated name keeps the plain ``user`` role.
    """
    from backend.routers.auth_pam import pam_authenticate

    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        raise _unauthorized()
    try:
        raw = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
        username, separator, password = raw.partition(":")
    except (ValueError, UnicodeDecodeError):
        raise _unauthorized("Malformed Basic credentials")
    if not separator or not username or not password:
        raise _unauthorized()

    client_ip = request.client.host if request.client else "?"
    if _dav_limited(client_ip, username):
        logger.warning("WebDAV rate limit hit for %s from %s", username, client_ip)
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts",
            headers={"WWW-Authenticate": _WWWAuthenticate, "Retry-After": "600"},
        )
    if not pam_authenticate(username, password):
        _dav_record_failure(client_ip, username)
        # Credentials themselves are never logged.
        logger.warning("WebDAV authentication failed for user %r from %s", username, client_ip)
        raise _unauthorized()
    _dav_clear(client_ip, username)

    record = users_store.find_username(username)
    if record is not None and not users_store.is_active(record):
        logger.warning("WebDAV auth for disabled account %r from %s", username, client_ip)
        raise _unauthorized("Account is disabled")
    role = str(record.get("role") or "user") if record else "user"
    return username, role


# ── admin toggle API ─────────────────────────────────────────────────────────


class WebdavShareCreate(BaseModel):
    """Request body for POST /api/shares/webdav."""

    name: str
    path: str
    model_config = {"extra": "forbid"}


@admin_router.get("")
async def api_list_webdav_shares() -> dict:
    shares = await asyncio.to_thread(webdav_service.list_shares)
    return {"shares": shares, "total": len(shares)}


@admin_router.post("", status_code=201)
async def api_enable_webdav_share(body: WebdavShareCreate) -> dict:
    # sanitize_share: only /home, /mnt and /media; never DATA_DIR; the admin's
    # own scope must cover the path.
    path = path_scope.sanitize_share(body.path)
    try:
        result = await asyncio.to_thread(webdav_service.enable_share, body.name, path)
    except webdav_service.WebdavValidationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    emit_event("success", "WebDAV share enabled", f"{result['name']} → {result['path']}", source="webdav")
    return result


@admin_router.delete("/{name}")
async def api_disable_webdav_share(name: str) -> dict:
    result = await asyncio.to_thread(webdav_service.disable_share, name)
    if result.get("removed"):
        emit_event("info", "WebDAV share disabled", name, source="webdav")
    return result


# ── /dav endpoint ────────────────────────────────────────────────────────────


def _share_or_404(name: str) -> dict:
    share = webdav_service.get_enabled_share(unquote(name))
    if share is None:
        # Missing and disabled answer identically — nothing leaks.
        raise HTTPException(status_code=404, detail="Not found")
    return share


def _destination_rel(request: Request, share: dict) -> str:
    """Parse the COPY/MOVE Destination header into a share-relative path."""
    dest = request.headers.get("destination", "")
    if not dest:
        raise HTTPException(status_code=400, detail="Destination header required")
    parts = urlsplit(dest)
    path = unquote(parts.path)
    prefix = f"/dav/{share['name']}"
    if path == prefix:
        raise HTTPException(status_code=400, detail="Destination must differ from the source")
    if not path.startswith(prefix + "/"):
        # Only same-share destinations are supported in v1 (no cross-share moves).
        raise HTTPException(status_code=400, detail="Destination must be within the same WebDAV share")
    return path[len(prefix) :].lstrip("/")


@dav_router.api_route("/{share}", methods=_DAV_METHODS)
@dav_router.api_route("/{share}/{path:path}", methods=_DAV_METHODS)
async def dav_endpoint(request: Request, share: str, path: str = "") -> Response:
    method = request.method.upper()

    # Auth first — an unauthenticated caller never learns whether a share exists.
    username, role = await asyncio.to_thread(_basic_identity, request)

    share_entry = _share_or_404(share)
    # Scope + containment: raises 403/404 with a real detail (hard rule —
    # surface the detail, never a bare status).
    real = webdav_service.resolve_target(share_entry, path, username, role)

    if method == "OPTIONS":
        return Response(
            status_code=200,
            headers={
                "DAV": "1, 2",
                "Allow": _SUPPORTED_ALLOW,
                "Content-Length": "0",
            },
        )
    if method in ("LOCK", "UNLOCK"):
        # Optional per the ticket — honest 501 instead of silent misbehaviour.
        return Response(status_code=501, headers={"Allow": _SUPPORTED_ALLOW})
    if method == "PROPFIND":
        depth = (request.headers.get("depth") or "1").lower()
        if depth not in ("0", "1", "infinity"):
            raise HTTPException(status_code=400, detail="Unsupported Depth header")
        xml = await asyncio.to_thread(
            webdav_service.propfind_xml,
            share_entry["name"],
            real,
            {"0": 0, "1": 1, "infinity": 2}[depth],
        )
        return Response(content=xml, status_code=207, media_type="application/xml; charset=utf-8")
    if method in ("GET", "HEAD"):
        if os.path.isdir(real):
            raise HTTPException(status_code=405, detail="Method not allowed on a collection")
        if not os.path.exists(real):
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(real, filename=None, headers={"Accept-Ranges": "bytes"})
    if method == "PUT":
        body = await request.body()
        created = await asyncio.to_thread(webdav_service.write_file, real, body)
        return Response(status_code=201 if created else 204)
    if method == "DELETE":
        if not os.path.exists(real):
            raise HTTPException(status_code=404, detail="Not found")
        await asyncio.to_thread(webdav_service.delete_path, real)
        return Response(status_code=204)
    if method == "MKCOL":
        await asyncio.to_thread(webdav_service.make_collection, real)
        return Response(status_code=201)
    if method in ("COPY", "MOVE"):
        dest_rel = _destination_rel(request, share_entry)
        dest_real = webdav_service.resolve_target(share_entry, dest_rel, username, role)
        await asyncio.to_thread(webdav_service.copy_or_move, real, dest_real, method == "MOVE")
        return Response(status_code=201 if method == "COPY" else 204)

    # POST and anything else: 405 with the supported set.
    raise HTTPException(status_code=405, detail="Method not allowed", headers={"Allow": _SUPPORTED_ALLOW})
