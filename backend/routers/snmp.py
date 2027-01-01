"""SNMP configuration router."""

import logging
from fastapi import APIRouter, HTTPException, Depends

logger = logging.getLogger("ethos-nas.routers.snmp")

from backend.routers.auth import require_admin
from backend.services import snmp_service as ss

router = APIRouter(dependencies=[Depends(require_admin)])


@router.get("/config")
async def snmp_config_get():
    return ss.get_config()


@router.post("/config")
async def snmp_config_post(payload: dict):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")
    try:
        cfg = ss.update_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return cfg


@router.post("/apply")
async def snmp_apply():
    # admin only
    result = ss.apply_config()
    if not result.get("applied"):
        raise HTTPException(status_code=502, detail=result.get("reason", "apply failed"))
    return result


@router.get("/probe")
async def snmp_probe():
    return ss.probe()
