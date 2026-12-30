"""Endpoint backup API router."""

import asyncio
import logging
import os
from fastapi import APIRouter, Depends, HTTPException

logger = logging.getLogger("ethos-nas.routers.endpoint_backup")

from backend.routers.auth import require_admin
from backend.services.backup_proc import OperationHandle
from backend.services import endpoint_backup_store
from backend.services.endpoint_backup_engine import run_endpoint_backup, run_restore

router = APIRouter(dependencies=[Depends(require_admin)])

@router.get("/devices")
async def list_devices():
    return {"devices": endpoint_backup_store.load_devices()}

@router.post("/devices")
async def create_device(body: dict):
    name = body.get("name")
    source_path = body.get("source_path")
    if not name or not source_path:
        raise HTTPException(status_code=400, detail="name and source_path required")
    device = endpoint_backup_store.add_device({"name": name, "source_path": source_path, "status": "idle"})
    return {"ok": True, "device": device}

@router.put("/devices/{device_id}")
async def update_device(device_id: str, body: dict):
    device = endpoint_backup_store.update_device(device_id, body)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True, "device": device}

@router.delete("/devices/{device_id}")
async def delete_device(device_id: str):
    ok = endpoint_backup_store.delete_device(device_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"ok": True}

@router.get("/schedules")
async def list_schedules():
    return {"schedules": endpoint_backup_store.load_schedules()}

@router.post("/schedules")
async def create_schedule(body: dict):
    device_id = body.get("device_id")
    destination = body.get("destination")
    name = body.get("name") or f"Endpoint {device_id}"
    if not device_id or not destination:
        raise HTTPException(status_code=400, detail="device_id and destination required")
    device = endpoint_backup_store.find_device(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    schedule = endpoint_backup_store.add_schedule({
        "name": name,
        "device_id": device_id,
        "destination": destination,
        "enabled": True,
    })
    return {"ok": True, "schedule": schedule}

@router.post("/schedules/{schedule_id}/run")
async def run_schedule(schedule_id: str):
    schedule = endpoint_backup_store.find_schedule(schedule_id)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    op = OperationHandle(schedule_id, "endpoint-backup", schedule, "manual")
    result = await run_endpoint_backup(schedule, op)
    if result["status"] == "failed":
        raise HTTPException(status_code=500, detail=result.get("error"))
    return {"ok": True, "generation": result.get("generation"), "status": result.get("status")}

@router.get("/schedules/{schedule_id}/generations")
async def list_generations(schedule_id: str):
    schedule = endpoint_backup_store.find_schedule(schedule_id)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    dest = os.path.abspath(schedule.get("destination") or "")
    snap_dir = os.path.join(dest, "snapshots")
    gens = []
    if os.path.isdir(snap_dir):
        for name in os.listdir(snap_dir):
            p = os.path.join(snap_dir, name)
            if os.path.isdir(p):
                manifest_path = os.path.join(p, "manifest.json")
                if os.path.isfile(manifest_path):
                    import json
                    with open(manifest_path, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                    gens.append({"generation": name, "manifest": manifest})
    return {"generations": gens}

@router.post("/schedules/{schedule_id}/restore")
async def restore_schedule(schedule_id: str, body: dict):
    generation = body.get("generation")
    target = body.get("target")
    if not generation or not target:
        raise HTTPException(status_code=400, detail="generation and target required")
    schedule = endpoint_backup_store.find_schedule(schedule_id)
    if not schedule:
        raise HTTPException(status_code=404, detail="Schedule not found")
    op = OperationHandle(schedule_id, "endpoint-restore", schedule, "manual")
    result = await run_restore(schedule, generation, target, op)
    if result["status"] == "failed":
        raise HTTPException(status_code=500, detail=result.get("error"))
    return {"ok": True, "result": result}

@router.get("/history")
async def history():
    return {"history": endpoint_backup_store.load_history()}

@router.get("/devices/{device_id}/status")
async def device_status(device_id: str):
    device = endpoint_backup_store.find_device(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    schedules = [s for s in endpoint_backup_store.load_schedules() if s.get("device_id") == device_id]
    return {
        "device": device,
        "schedules": schedules,
        "last_result": device.get("last_result"),
        "last_run_at": device.get("last_run_at"),
    }