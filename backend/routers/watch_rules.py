"""Watch-rules API router.

Endpoints:
GET  /api/watch-rules/rules
POST /api/watch-rules/rules
PATCH /api/watch-rules/rules/{id}
DELETE /api/watch-rules/rules/{id}
GET  /api/watch-rules/history
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

logger = logging.getLogger("ethos-nas.routers.watch_rules")
from pydantic import BaseModel, Field
from typing import List, Optional

from backend.routers.auth import require_admin
from backend.services import watch_rules as wr

router = APIRouter(dependencies=[Depends(require_admin)])


class ActionModel(BaseModel):
    type: str = Field(..., description="move | extract | transcode | notify")
    dest: Optional[str] = Field(None)
    title: Optional[str] = Field(None)
    message: Optional[str] = Field(None)


class RuleCreateModel(BaseModel):
    name: str = Field(default="Unnamed rule")
    watch_path: str
    glob: str = "*"
    event: str = "created"
    actions: List[ActionModel] = []


class RulePatchModel(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    watch_path: Optional[str] = None
    glob: Optional[str] = None
    event: Optional[str] = None
    actions: Optional[List[ActionModel]] = None


@router.get("/rules")
def list_rules() -> List[dict]:
    return wr.list_rules()


@router.post("/rules")
def create_rule(rule: RuleCreateModel):
    data = rule.dict()
    created = wr.create_rule(data)
    return created


@router.patch("/rules/{rule_id}")
def update_rule(rule_id: str, patch: RulePatchModel):
    data = {k: v for k, v in patch.dict().items() if v is not None}
    updated = wr.update_rule(rule_id, data)
    if not updated:
        raise HTTPException(status_code=404, detail="Rule not found")
    return updated


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str):
    ok = wr.delete_rule(rule_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"deleted": True}


@router.get("/history")
def get_history(limit: int = 200):
    if limit <= 0 or limit > 1000:
        limit = 200
    return wr.list_history(limit)


@router.post("/scan")
def trigger_scan():
    count = wr.scan_watched_folders()
    return {"processed": count}