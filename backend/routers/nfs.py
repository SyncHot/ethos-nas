"""EthOS NAS — NFS Export Management Router

REST (all admin-only, mounted before the Samba shares router so ``/nfs``
paths are never captured by ``/api/shares/{name}``):

- GET    /api/shares/nfs          — list EthOS-managed NFS exports + status
- POST   /api/shares/nfs          — add an export {path, clients[], enabled?}
- PUT    /api/shares/nfs/{id}     — update {clients?, enabled?}
- DELETE /api/shares/nfs/{id}     — remove an export

Functionality:
- Renders the EthOS block of /etc/exports (foreign lines preserved)
- Validates client specs and paths before writing (testparm-equivalent gate)
- Applies with ``exportfs -r`` and rolls back on failure
"""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import path_scope
from backend.services.notifications_service import emit_event
from backend.services.nfs_service import (
    NfsUnavailable,
    NfsValidationError,
    add_export,
    delete_export,
    get_exports,
    get_status,
    install_server,
    update_export,
)

logger = logging.getLogger("ethos-nas.routers.nfs")
router = APIRouter(
    dependencies=[Depends(require_admin), Depends(path_scope.scope_request)],
)


class NfsExportCreate(BaseModel):
    """Request body for POST /api/shares/nfs."""

    path: str
    clients: list[str] = Field(min_length=1, max_length=64)
    enabled: bool = True
    sec: str = "sys"
    v4_enabled: bool = False
    v4_fsid: Optional[str] = None
    model_config = {"extra": "forbid"}


class NfsExportUpdate(BaseModel):
    """Request body for PUT /api/shares/nfs/{id} — only provided fields change."""

    clients: Optional[list[str]] = Field(default=None, min_length=1, max_length=64)
    enabled: Optional[bool] = None
    sec: Optional[str] = None
    v4_enabled: Optional[bool] = None
    v4_fsid: Optional[str] = None
    model_config = {"extra": "forbid"}


@router.get("")
async def api_list_nfs_exports() -> dict:
    """List EthOS-managed NFS exports plus the host NFS status."""
    try:
        exports, status = await asyncio.gather(
            asyncio.to_thread(get_exports),
            asyncio.to_thread(get_status),
        )
        return {"exports": exports, "total": len(exports), "status": status}
    except Exception:
        logger.error("Failed to list NFS exports", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list NFS exports")


@router.post("/install-server")
async def api_install_nfs_server() -> dict:
    """Install the NFS server through the privileged helper (admin, #357).

    Nothing is installed without this explicit admin call; a second call is a
    no-op while the server is present. After a real install ``exportfs -r``
    re-applies /etc/exports and the fresh host status comes back so the NFS
    card can re-validate instead of showing the 503 “NFS server missing”.
    """
    from backend.services.package_schema import PackageError

    try:
        result = await asyncio.to_thread(install_server)
    except PackageError as exc:
        logger.error("NFS server install refused (%s)", exc.detail)
        raise HTTPException(status_code=exc.status or 500, detail=exc.detail) from exc
    except RuntimeError as exc:
        # The helper (or exportfs) failed with a real cause — e.g. a missing
        # sudoers rule (#377). Surface it instead of a generic "failed".
        logger.error("NFS server install failed: %s", exc)
        emit_event("error", "NFS server install failed", str(exc)[:300], source="nfs")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception:
        logger.error("Failed to install the NFS server", exc_info=True)
        emit_event("error", "NFS server install failed", "See the EthOS logs for details", source="nfs")
        raise HTTPException(status_code=500, detail="Failed to install the NFS server") from None
    if result.get("already_installed"):
        emit_event("info", "NFS server already installed", "No action was needed", source="nfs")
    else:
        emit_event(
            "success",
            "NFS server installed",
            "nfs-kernel-server is ready — exports can be applied now",
            source="nfs",
        )
    return result


@router.post("", status_code=201)
async def api_add_nfs_export(body: NfsExportCreate) -> dict:
    """Add a new NFS export (path is scope-checked, then validated by the service)."""
    path = path_scope.sanitize(body.path)
    try:
        result = await asyncio.to_thread(add_export, path, body.clients, body.enabled, body.sec, body.v4_enabled, body.v4_fsid)
        emit_event("success", "NFS export added", f"{path} → {', '.join(body.clients)}", source="nfs")
        return result
    except NfsUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.detail)
    except ValueError as exc:  # NfsValidationError is a ValueError subclass → 400
        raise HTTPException(status_code=400, detail=str(exc))
    except PermissionError:
        logger.error("Permission denied while adding NFS export (path=%s)", path, exc_info=True)
        emit_event("error", "NFS export creation failed", path, source="nfs")
        raise HTTPException(
            status_code=403,
            detail=(
                "Permission denied — cannot write /etc/exports. "
                "Run setup_scripts/setup_service.sh as root to install the NOPASSWD rules."
            ),
        )
    except Exception:
        logger.error("Failed to add NFS export (path=%s)", path, exc_info=True)
        emit_event("error", "NFS export creation failed", path, source="nfs")
        raise HTTPException(status_code=500, detail="Failed to add NFS export")


@router.put("/{export_id}")
async def api_update_nfs_export(export_id: str, body: NfsExportUpdate) -> dict:
    """Update an export's client list and/or enabled flag."""
    try:
        result = await asyncio.to_thread(update_export, export_id, body.clients, body.enabled, body.sec, body.v4_enabled, body.v4_fsid)
        emit_event("info", "NFS export updated", export_id, source="nfs")
        return result
    except NfsUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.detail)
    except NfsValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError:
        logger.error("Permission denied while updating NFS export (id=%s)", export_id, exc_info=True)
        emit_event("error", "NFS export update failed", export_id, source="nfs")
        raise HTTPException(
            status_code=403,
            detail=(
                "Permission denied — cannot write /etc/exports. "
                "Run setup_scripts/setup_service.sh as root to install the NOPASSWD rules."
            ),
        )
    except Exception:
        logger.error("Failed to update NFS export (id=%s)", export_id, exc_info=True)
        emit_event("error", "NFS export update failed", export_id, source="nfs")
        raise HTTPException(status_code=500, detail="Failed to update NFS export")


@router.delete("/{export_id}")
async def api_delete_nfs_export(export_id: str) -> dict:
    """Remove an EthOS-managed NFS export."""
    try:
        result = await asyncio.to_thread(delete_export, export_id)
        emit_event("warning", "NFS export removed", export_id, source="nfs")
        return result
    except NfsUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError:
        logger.error("Permission denied while deleting NFS export (id=%s)", export_id, exc_info=True)
        emit_event("error", "NFS export removal failed", export_id, source="nfs")
        raise HTTPException(
            status_code=403,
            detail=(
                "Permission denied — cannot write /etc/exports. "
                "Run setup_scripts/setup_service.sh as root to install the NOPASSWD rules."
            ),
        )
    except Exception:
        logger.error("Failed to delete NFS export (id=%s)", export_id, exc_info=True)
        emit_event("error", "NFS export removal failed", export_id, source="nfs")
        raise HTTPException(status_code=500, detail="Failed to delete NFS export")
