"""EthOS NAS — Metrics History Router

REST:
- GET /api/metrics/system/history?hours=... — CPU/RAM/disk/network history
- GET /api/metrics/processes/history?pid=...&hours=... — per-process history
- GET /api/metrics/export?format=csv — export CSV
"""

import asyncio
import logging
from fastapi import APIRouter, Query

logger = logging.getLogger("ethos-nas.routers.metrics")

from backend.routers.auth import require_admin
from backend.services import metrics_history_service as mhs

router = APIRouter()

@router.get("/system/history")
async def metrics_system_history(hours: int = Query(default=168, ge=1, le=2160)) -> dict:
    data = await asyncio.to_thread(mhs.get_system_history, hours)
    return data

@router.get("/processes/history")
async def metrics_processes_history(pid: int | None = Query(default=None), hours: int = Query(default=168, ge=1, le=2160)) -> dict:
    data = await asyncio.to_thread(mhs.get_process_history, pid, hours)
    return data

@router.get("/export")
async def metrics_export() -> dict:
    csv_bytes = await asyncio.to_thread(mhs.export_csv)
    return {"csv": csv_bytes.decode("utf-8")}