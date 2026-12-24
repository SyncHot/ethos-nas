"""Central task registry API (issue #454).

One admin-only surface over the existing periodic tasks: ``GET /api/tasks``
lists every backup schedule and EthOS-managed cron job with its next run, last
result and duration; ``PUT /api/tasks/{task_id}`` toggles a task on/off through
the source's own persisted store (backup schedule flag / crontab marker), so
the state survives a restart. No new scheduler engine lives here — see
`services/scheduled_tasks.py`.
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.routers import cron as cron_router
from backend.routers.auth import require_admin
from backend.services import backup_store, scheduled_tasks

logger = logging.getLogger("ethos-nas.routers.tasks")

router = APIRouter(dependencies=[Depends(require_admin)])


class TaskToggle(BaseModel):
    enabled: bool
    model_config = {"extra": "forbid"}


def _split_task_id(task_id: str) -> tuple[str, str]:
    source, _, ref = task_id.partition(":")
    if source not in ("backup", "cron") or not ref:
        raise HTTPException(status_code=400, detail="Invalid task id — expected <backup|cron>:<id>")
    return source, ref


def _find(tasks: list[dict], task_id: str) -> dict | None:
    return next((task for task in tasks if task["id"] == task_id), None)


@router.get("")
async def list_tasks() -> dict:
    """Every scheduled task with next_run, last_result and duration."""
    async with cron_router._CRON_LOCK:  # shared with /api/cron — one crontab reader
        text = await asyncio.to_thread(cron_router._read_crontab)
        cron_jobs = cron_router._parse_crontab(text)
    try:
        return {"tasks": scheduled_tasks.list_tasks(cron_jobs)}
    except Exception:
        logger.error("Could not build the task registry", exc_info=True)
        raise HTTPException(status_code=500, detail="Task registry unavailable")


@router.put("/{task_id}")
async def toggle_task(task_id: str, body: TaskToggle) -> dict:
    """Enable or disable one task; the change persists across restarts."""
    source, ref = _split_task_id(task_id)

    if source == "backup":
        if backup_store.find_schedule(ref) is None:
            raise HTTPException(status_code=404, detail=f"Backup schedule {ref} not found")
        backup_store.patch_schedule(ref, {"enabled": body.enabled})
        logger.info("Task %s %s via the task registry", task_id, "disabled" if not body.enabled else "enabled")
        tasks = scheduled_tasks.backup_tasks()
    else:
        async with cron_router._CRON_LOCK:
            text = await asyncio.to_thread(cron_router._read_crontab)
            jobs = cron_router._parse_crontab(text)
            found = next((job for job in jobs if job.get("id") == ref), None)
            if found is None:
                raise HTTPException(status_code=404, detail=f"Cron job {ref} not found")
            found["enabled"] = body.enabled
            new_text = cron_router._serialize_crontab(text, jobs)
            if not await asyncio.to_thread(cron_router._write_crontab, new_text):
                raise HTTPException(status_code=500, detail=cron_router._CRON_WRITE_FAILED)
        logger.info("Cron job %s %s via the task registry", ref, "disabled" if not body.enabled else "enabled")
        tasks = scheduled_tasks.cron_tasks(cron_router._parse_crontab(new_text))

    task = _find(tasks, task_id)
    if task is None:  # pragma: no cover — the source lists what we just wrote
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    return {"ok": True, "task": task}
