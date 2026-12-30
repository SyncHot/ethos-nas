"""Sync client API — pairing, selective sync, status/pause.

Routes for desktop sync client parity ticket #674.
"""

import logging
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.services import path_scope, sync_client_service

logger = logging.getLogger("ethos-nas.routers.sync_client")
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


class JobCreate(BaseModel):
    name: str
    source_path: str
    target_path: str


class PauseRequest(BaseModel):
    job_id: str
    paused: bool


class SelectiveRequest(BaseModel):
    job_id: str
    excludes: List[str]


class PairRequest(BaseModel):
    device_id: str
    device_name: str
    code: str


@router.get("/status")
async def api_status():
    jobs = sync_client_service.list_jobs()
    # For demo, ensure at least one job exists
    if not jobs:
        # create a demo job for QA VM ↔ host
        sync_client_service.create_job(
            name="QA↔Host Demo",
            source_path="/mnt/sync_demo",
            target_path="/home/qa/sync_demo"
        )
        jobs = sync_client_service.list_jobs()
    return {"jobs": jobs, "paired_devices": sync_client_service.get_state().get("paired_devices", [])}


@router.post("/jobs")
async def api_create_job(body: JobCreate):
    # Basic path sanitation check (scope already enforced by dependency)
    job = sync_client_service.create_job(body.name, body.source_path, body.target_path)
    return {"ok": True, "job": job}


@router.post("/pause")
async def api_pause(body: PauseRequest):
    ok = sync_client_service.set_paused(body.job_id, body.paused)
    if not ok:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job_id": body.job_id, "paused": body.paused}


@router.get("/pairing")
async def api_pairing():
    code = sync_client_service.get_pairing_code()
    return {"pairing_code": code, "paired_devices": sync_client_service.get_state().get("paired_devices", [])}


@router.post("/pair")
async def api_pair(body: PairRequest):
    if sync_client_service.get_pairing_code() != body.code:
        raise HTTPException(status_code=403, detail="Invalid pairing code")
    ok = sync_client_service.pair_device(body.device_id, body.device_name)
    if not ok:
        raise HTTPException(status_code=409, detail="Device already paired")
    return {"ok": True, "device_id": body.device_id}


@router.get("/selective/{job_id}")
async def api_selective_get(job_id: str):
    job = sync_client_service.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job_id": job_id, "excludes": job.get("selective_excludes", [])}


@router.post("/selective")
async def api_selective_update(body: SelectiveRequest):
    ok = sync_client_service.update_selective_excludes(body.job_id, body.excludes)
    if not ok:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job_id": body.job_id, "excludes": body.excludes}