"""FIM API router.

Endpoints:
GET  /api/fim/rules
POST /api/fim/rules
PATCH /api/fim/rules/{id}
DELETE /api/fim/rules/{id}
POST /api/fim/rules/{id}/baseline
POST /api/fim/scan
POST /api/fim/rules/{id}/worm/enable
POST /api/fim/rules/{id}/worm/disable
GET  /api/fim/history
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

logger = logging.getLogger("ethos-nas.routers.fim")
from pydantic import BaseModel
from typing import List, Optional

from backend.routers.auth import require_admin
from backend.services import fim_service

router = APIRouter(dependencies=[Depends(require_admin)])

class RuleCreateModel(BaseModel):
    name: str
    path: str
    enabled: Optional[bool] = True
    worm_enabled: Optional[bool] = False

class RulePatchModel(BaseModel):
    name: Optional[str] = None
    path: Optional[str] = None
    enabled: Optional[bool] = None
    worm_enabled: Optional[bool] = None

@router.get("/rules")
def list_rules():
    return fim_service.list_rules()

@router.post("/rules")
def create_rule(rule: RuleCreateModel):
    return fim_service.create_rule(rule.dict())

@router.patch("/rules/{rule_id}")
def update_rule(rule_id: str, patch: RulePatchModel):
    data = {k: v for k, v in patch.dict().items() if v is not None}
    updated = fim_service.update_rule(rule_id, data)
    if not updated:
        raise HTTPException(status_code=404, detail="Rule not found")
    return updated

@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str):
    ok = fim_service.delete_rule(rule_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"deleted": True}

@router.post("/rules/{rule_id}/baseline")
def compute_baseline(rule_id: str):
    try:
        return fim_service.compute_baseline(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/scan")
def trigger_scan():
    return fim_service.scan_all()

@router.post("/rules/{rule_id}/worm/enable")
def enable_worm(rule_id: str):
    try:
        ok = fim_service.enable_worm(rule_id)
        if not ok:
            raise HTTPException(status_code=500, detail="chattr failed")
        return {"worm_enabled": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/rules/{rule_id}/worm/disable")
def disable_worm(rule_id: str):
    try:
        ok = fim_service.disable_worm(rule_id)
        if not ok:
            raise HTTPException(status_code=500, detail="chattr failed")
        return {"worm_enabled": False}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.get("/history")
def get_history(limit: int = 200):
    if limit <= 0 or limit > 1000:
        limit = 200
    return fim_service.list_history(limit)