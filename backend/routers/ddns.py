"""EthOS NAS — DDNS updater Router (#146, F-07 remote access).

REST (mounted at /api/ddns, admin only):
- GET    /config   — current DDNS config (provider secret masked as ********)
- PUT    /config   — save the config (empty/masked secret keeps the stored one)
- GET    /status   — last check/update time+result and the recent history
- POST   /test     — run one check cycle now (probe semantics: 200 + ok flag;
                     an incomplete config is a 400 request error)

The background checker lives in services/ddns_service.py (started from the
app lifespan); failures also land in the log system via emit_event/logger.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import ddns_service

logger = logging.getLogger("ethos-nas.routers.ddns")
router = APIRouter(dependencies=[Depends(require_admin)])


class DdnsConfigBody(BaseModel):
    enabled: bool = False
    provider: str = "custom"
    hostname: str = ""
    update_url: str = ""
    username: str = ""
    secret: str = ""
    interval_minutes: int = ddns_service.DEFAULT_INTERVAL_MINUTES


@router.get("/config")
async def get_config() -> dict:
    return {"config": ddns_service.public_config()}


@router.put("/config")
async def put_config(body: DdnsConfigBody) -> dict:
    try:
        config = ddns_service.update_config(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "config": config}


@router.get("/status")
async def get_status() -> dict:
    return {"status": ddns_service.get_status()}


@router.post("/test")
async def test_update() -> dict:
    """Run one check cycle immediately. A completed-but-failed update stays a
    200 with ``ok: false`` (probe semantics); an unusable config is a 400."""
    config = ddns_service.public_config()
    if config.get("provider") == "custom" and not config.get("update_url"):
        raise HTTPException(status_code=400, detail="Configure the update URL before testing")
    if config.get("provider") in ("duckdns", "no-ip", "dynv6") and not config.get("hostname"):
        raise HTTPException(status_code=400, detail="Configure the hostname before testing")
    import asyncio

    result = await asyncio.to_thread(ddns_service.run_check, True)
    return {"ok": bool(result.get("ok")), "detail": result.get("detail", ""), "status": ddns_service.get_status()}
