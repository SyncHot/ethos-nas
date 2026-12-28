"""EthOS NAS — Editor SSH remote-host manager (#525).

REST (all under /api/editor/ssh, JWT required by the main.py middleware):
- GET    /hosts                — list hosts visible to the caller (own + all for admin)
- POST   /hosts                — add a host (key or password; encrypted at rest)
- PUT    /hosts/{host_id}      — update host data
- DELETE /hosts/{host_id}      — remove a host
- POST   /hosts/{host_id}/test — connection test (banner/server version or readable 4xx)
- GET    /hosts/{host_id}/projects?path=/abs/path — read-only project dir listing
- GET    /hosts/{host_id}/forwards — list SSH local port forwards for a host
- POST   /hosts/{host_id}/forwards — create a new forward (local/remote ports validated)
- POST   /hosts/{host_id}/forwards/{fwd_id}/start — start a forward (spawns ssh -N -L)
- POST   /hosts/{host_id}/forwards/{fwd_id}/stop  — stop a running forward

AuthZ: hosts are per-user (`owner`); a user manages only their own hosts,
admins manage every host. Validation failures and SSH errors surface as 400
with readable details — never 500. Secrets never appear in responses or logs
(see services/editor_ssh_service.py).
"""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from backend.services import editor_ssh_service as svc
from backend.services import editor_ssh_forwards as fwd

logger = logging.getLogger("ethos-nas.routers.editor_ssh")
router = APIRouter()


class HostIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    hostname: str = Field(min_length=1, max_length=254)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=32)
    auth_type: Literal["key", "password"]
    private_key: str | None = Field(default=None, max_length=65536)
    password: str | None = Field(default=None, max_length=4096)
    sudo_enabled: bool = Field(default=False)


class ForwardIn(BaseModel):
    local_port: int = Field(ge=1, le=65535)
    remote_port: int = Field(ge=1, le=65535)


class WriteFileIn(BaseModel):
    content: str = Field(max_length=512*1024)
    expected_mtime: int | None = None


def _current_user(request: Request) -> dict:
    user = getattr(request.state, "current_user", None) or {}
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _is_admin(user: dict) -> bool:
    return str(user.get("role") or "user") == "admin"


def _http(exc: Exception) -> HTTPException:
    """Map service errors to readable 4xx responses."""
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, svc.SshError):
        detail = str(exc)
        if hasattr(exc, "error_class"):
            detail = f"{exc.error_class}: {detail}"
        return HTTPException(status_code=400, detail=detail)
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    logger.error("Unexpected editor-ssh error: %s", type(exc).__name__, exc_info=True)
    return HTTPException(status_code=500, detail="Internal error")


@router.get("/hosts")
def list_hosts(request: Request) -> dict:
    user = _current_user(request)
    try:
        hosts = svc.list_hosts(str(user.get("username", "")), _is_admin(user))
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc
    return {"hosts": hosts}


@router.post("/hosts", status_code=201)
def create_host(request: Request, body: HostIn) -> dict:
    user = _current_user(request)
    try:
        rec = svc.create_host(str(user.get("username", "")), body.model_dump())
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc
    return rec


@router.put("/hosts/{host_id}")
def update_host(request: Request, host_id: str, body: HostIn) -> dict:
    user = _current_user(request)
    try:
        rec = svc.update_host(str(user.get("username", "")), _is_admin(user), host_id, body.model_dump())
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc
    return rec


@router.delete("/hosts/{host_id}", status_code=204)
def delete_host(request: Request, host_id: str) -> None:
    user = _current_user(request)
    try:
        svc.delete_host(str(user.get("username", "")), _is_admin(user), host_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc
    # clean up forwards regardless of outcome (ignore errors)
    try:
        fwd.delete_host_forwards(host_id)
    except Exception:
        logger.debug("Failed to clean forwards for host %s", host_id, exc_info=True)


@router.post("/hosts/{host_id}/test")
def test_host(request: Request, host_id: str) -> dict:
    user = _current_user(request)
    try:
        rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        return svc.test_connection(rec)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc


@router.get("/hosts/{host_id}/projects")
def list_projects(request: Request, host_id: str, path: str = Query(min_length=1, max_length=4096)) -> dict:
    user = _current_user(request)
    try:
        rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        return svc.list_projects(rec, path)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:  # noqa: BLE001 — mapped below
        raise _http(exc) from exc


@router.get("/hosts/{host_id}/tree")
def list_tree(request: Request, host_id: str, path: str = Query(min_length=1, max_length=4096)) -> dict:
    user = _current_user(request)
    try:
        rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        return svc.list_projects(rec, path)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:
        raise _http(exc) from exc


@router.get("/hosts/{host_id}/file")
def read_file_endpoint(request: Request, host_id: str, path: str = Query(min_length=1, max_length=4096)) -> dict:
    user = _current_user(request)
    try:
        rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        return svc.read_file(rec, path)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:
        raise _http(exc) from exc


@router.put("/hosts/{host_id}/file")
def write_file_endpoint(request: Request, host_id: str, path: str = Query(min_length=1, max_length=4096), body: WriteFileIn = ...) -> dict:
    user = _current_user(request)
    try:
        rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        return svc.write_file(rec, path, body.content, body.expected_mtime)
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except HTTPException:
        raise
    except Exception as exc:
        raise _http(exc) from exc


@router.get("/hosts/{host_id}/forwards")
def list_forwards(request: Request, host_id: str) -> dict:
    user = _current_user(request)
    try:
        # verify access
        svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        forwards = fwd.list_forwards(host_id)
        return {"forwards": forwards}
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/hosts/{host_id}/forwards", status_code=201)
def create_forward(request: Request, host_id: str, body: ForwardIn) -> dict:
    user = _current_user(request)
    try:
        svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        rec = fwd.create_forward(host_id, body.local_port, body.remote_port)
        return rec
    except KeyError:
        raise HTTPException(status_code=404, detail="Host not found") from None
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/hosts/{host_id}/forwards/{fwd_id}/start")
def start_forward(request: Request, host_id: str, fwd_id: str) -> dict:
    user = _current_user(request)
    try:
        host_rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        rec = fwd.start_forward(host_rec, fwd_id)
        return rec
    except KeyError:
        raise HTTPException(status_code=404, detail="Host or forward not found") from None
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/hosts/{host_id}/forwards/{fwd_id}/stop")
def stop_forward(request: Request, host_id: str, fwd_id: str) -> dict:
    user = _current_user(request)
    try:
        # verify access
        host_rec = svc.get_host_internal(str(user.get("username", "")), _is_admin(user), host_id)
        # verify forward belongs to this host
        forwards = fwd.list_forwards(host_id)
        if not any(f.get("id") == fwd_id for f in forwards):
            raise PermissionError("Forward does not belong to this host")
        rec = fwd.stop_forward(fwd_id)
        return rec
    except KeyError:
        raise HTTPException(status_code=404, detail="Host or forward not found") from None
    except Exception as exc:
        raise _http(exc) from exc
