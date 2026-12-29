"""EthOS NAS — Disk Power / Spin-down API (#659).

Mounted at /api/storage/disks/power.
Admin-only.

Endpoints:
GET    /settings          list per-disk power settings
POST   /settings          create setting
PATCH  /settings/{id}     update setting
DELETE /settings/{id}     remove setting
"""

import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import disk_power_service as svc

logger = logging.getLogger("ethos-nas.routers.disk_power")

router = APIRouter(dependencies=[Depends(require_admin)])


class DiskPowerSettingRequest(BaseModel):
    disk_id: str = Field(min_length=1, max_length=128)
    group: str = Field(default="", max_length=64)
    timeout_idle_minutes: int = Field(default=30, ge=1, le=1440)
    quiet_start: str = Field(default="", max_length=5)
    quiet_end: str = Field(default="", max_length=5)
    enabled: bool = True


def _http_error(exc: ValueError) -> HTTPException:
    msg = str(exc)
    status = 404 if msg.startswith("Unknown") else 400
    return HTTPException(status_code=status, detail=msg)


@router.get("/settings")
def list_settings() -> dict:
    try:
        entries = svc.list_settings()
        return {"items": entries, "total": len(entries)}
    except Exception:
        logger.error("Failed to list disk power settings", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not load disk power settings") from None


@router.post("/settings", status_code=201)
def create_setting(payload: DiskPowerSettingRequest) -> dict:
    try:
        entry = svc.create_setting(payload.model_dump())
        return entry
    except ValueError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Failed to create disk power setting", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not save disk power setting") from None


@router.patch("/settings/{entry_id}")
def update_setting(entry_id: str, payload: DiskPowerSettingRequest) -> dict:
    try:
        entry = svc.update_setting(entry_id, payload.model_dump())
    except ValueError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Failed to update disk power setting %s", entry_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not save disk power setting") from None
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Unknown disk power entry: {entry_id}")
    return entry


@router.delete("/settings/{entry_id}")
def delete_setting(entry_id: str) -> dict:
    try:
        removed = svc.delete_setting(entry_id)
    except Exception:
        logger.error("Failed to delete disk power setting %s", entry_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Could not delete disk power setting") from None
    if not removed:
        raise HTTPException(status_code=404, detail=f"Unknown disk power entry: {entry_id}")
    return {"ok": True}