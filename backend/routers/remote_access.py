"""Remote access wizard router."""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import remote_access_service

logger = logging.getLogger("ethos-nas.routers.remote_access")
router = APIRouter(dependencies=[Depends(require_admin)])

class OptionBody(BaseModel):
    option: Literal["tailscale", "wireguard", "relay"]

@router.get("/status")
async def get_status():
    status = remote_access_service.get_status()
    wizard = remote_access_service.get_wizard()
    return {"status": status, "wizard": wizard}

@router.post("/refresh")
async def refresh_status_endpoint():
    status = remote_access_service.refresh_status()
    return {"status": status}

@router.get("/readiness")
async def get_readiness(option: str = "wireguard"):
    if option not in ("tailscale", "wireguard", "relay"):
        raise HTTPException(status_code=400, detail="Invalid option")
    return remote_access_service.readiness_check(option)

@router.post("/wizard/option")
async def set_option(body: OptionBody):
    try:
        remote_access_service.set_wizard_option(body.option)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "option": body.option}

@router.post("/test")
async def test_remote_access():
    import asyncio
    result = await asyncio.to_thread(remote_access_service.run_final_test)
    return result