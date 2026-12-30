"""Push subscription router.

Public endpoints for PWA web push:
- GET /api/push/key
- POST /api/push/subscribe
- POST /api/push/unsubscribe

All endpoints require JWT except /api/push/key which is public.
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("ethos-nas.routers.push")

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from backend.routers.auth import require_role
from backend.services.push_service import (
    ensure_vapid_keys,
    get_vapid_public_key,
    subscribe as push_subscribe,
    unsubscribe as push_unsubscribe,
)

router = APIRouter(prefix="/api/push", tags=["push"])


class SubscribeIn(BaseModel):
    topic: str
    subscription: dict


class UnsubscribeIn(BaseModel):
    topic: str
    endpoint: str


@router.get("/key")
async def push_key() -> dict:
    """Return VAPID public key for service worker subscription."""
    try:
        pub = get_vapid_public_key()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="push unavailable") from exc
    return {"public_key": pub}


@router.post("/subscribe")
async def push_subscribe_endpoint(
    body: SubscribeIn,
    user: dict = Depends(require_role("user")),
) -> dict:
    if not body.topic or not body.subscription:
        raise HTTPException(status_code=400, detail="missing topic or subscription")
    res = push_subscribe(user.get("username", "unknown"), body.topic, body.subscription)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail"))
    return res


@router.post("/unsubscribe")
async def push_unsubscribe_endpoint(
    body: UnsubscribeIn,
    user: dict = Depends(require_role("user")),
) -> dict:
    if not body.topic or not body.endpoint:
        raise HTTPException(status_code=400, detail="missing topic or endpoint")
    res = push_unsubscribe(user.get("username", "unknown"), body.topic, body.endpoint)
    return res