"""Cloud Sync API router.

Endpoints:
- GET /api/cloud-sync/schedules
- POST /api/cloud-sync/schedules
- PATCH /api/cloud-sync/schedules/{id}
- DELETE /api/cloud-sync/schedules/{id}
- POST /api/cloud-sync/schedules/{id}/run
- GET /api/cloud-sync/history
- GET /api/cloud-sync/remotes
- POST /api/cloud-sync/remotes/test
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import path_scope
from backend.services.cloud_sync_store import (
    add_schedule,
    delete_schedule,
    find_schedule,
    load_history,
    load_schedules,
    patch_schedule,
    replace_schedule,
    public_schedule,
)
from backend.services.cloud_sync_service import list_remotes, sync_schedule, test_remote
from backend.services.backup_proc import OperationHandle

logger = logging.getLogger("ethos-nas.routers.cloud_sync")
router = APIRouter(dependencies=[Depends(require_admin), Depends(path_scope.scope_request)])


class ScheduleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    source: str
    remote: str
    remote_path: str
    direction: str = Field(default="oneway_up")
    cron: str = Field(default="0 2 * * *")
    enabled: bool = True
    bwlimit: Optional[str] = ""


class ScheduleUpdate(BaseModel):
    name: Optional[str] = None
    source: Optional[str] = None
    remote: Optional[str] = None
    remote_path: Optional[str] = None
    direction: Optional[str] = None
    cron: Optional[str] = None
    enabled: Optional[bool] = None
    bwlimit: Optional[str] = None


@router.get("/schedules")
async def api_list_schedules():
    schedules = [public_schedule(s) for s in load_schedules()]
    return {"schedules": schedules}


@router.post("/schedules")
async def api_create_schedule(body: ScheduleCreate):
    # validate source path via scope
    try:
        safe_src = path_scope.sanitize(body.source)
    except Exception as exc:
        raise HTTPException(status_code=403, detail=f"Source outside scope: {exc}")
    entry = {
        "name": body.name,
        "source": safe_src,
        "remote": body.remote,
        "remote_path": body.remote_path,
        "direction": body.direction,
        "cron": body.cron,
        "enabled": body.enabled,
        "bwlimit": body.bwlimit,
    }
    added = add_schedule(entry)
    return public_schedule(added)


@router.patch("/schedules/{schedule_id}")
async def api_patch_schedule(schedule_id: str, body: ScheduleUpdate):
    existing = find_schedule(schedule_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Schedule not found")
    updates = body.model_dump(exclude_unset=True)
    if "source" in updates:
        try:
            updates["source"] = path_scope.sanitize(updates["source"])
        except Exception as exc:
            raise HTTPException(status_code=403, detail=f"Source outside scope: {exc}")
    updated = replace_schedule(schedule_id, updates)
    if not updated:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return public_schedule(updated)


@router.delete("/schedules/{schedule_id}")
async def api_delete_schedule(schedule_id: str):
    ok = delete_schedule(schedule_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return {"ok": True}


@router.post("/schedules/{schedule_id}/run")
async def api_run_schedule(schedule_id: str):
    sched = find_schedule(schedule_id)
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
    op = OperationHandle(schedule_id, "cloud-sync", sched, "manual")
    result = await sync_schedule(sched, op)
    return {"schedule_id": schedule_id, "result": result}


@router.get("/history")
async def api_history(limit: int = Query(50, ge=1, le=200)):
    hist = load_history()[:limit]
    return {"history": hist}


@router.get("/remotes")
async def api_remotes():
    try:
        remotes = await list_remotes()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"remotes": remotes}


@router.post("/remotes/test")
async def api_test_remote(remote: str = Query(..., min_length=1, max_length=120)):
    try:
        res = await test_remote(remote)
    except Exception as exc:
        logger.error("Remote test failed", exc_info=True)
        res = {"ok": False, "detail": str(exc)}
    return res
