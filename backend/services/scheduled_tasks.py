"""Central task registry (issue #454) — one view over the existing periodic tasks.

EthOS already runs scheduled work through two subsystems:

* **Backup schedules** (`services/backup_store.py`, fired by
  `services/backup_scheduler.py`) — each schedule carries ``enabled``, ``cron``
  and, after a run, ``last_run_at`` / ``last_status`` / ``last_error``; the run
  duration lives in the backup history.
* **EthOS-managed cron jobs** (crontab lines tagged
  ``# ETHOS-CRON:<id>:<enabled>``, executed through
  `services/cron_runner.py`, recorded in `services/cron_runs.py`).

This module adds **no scheduler of its own** — it merges those sources into one
list (``next_run``, ``last_result``, ``duration_s``) for ``GET /api/tasks`` and
the Settings → Tasks UI. Enable/disable toggles are delegated to each source's
own persisted store (``backup_store.patch_schedule`` / the crontab marker), so
they survive a process restart.
"""

import logging
from typing import Optional

from backend.services import backup_store, cron_runs, cron_utils

logger = logging.getLogger("ethos-nas.services.scheduled_tasks")


def _duration_from_history(schedule_id: str) -> Optional[float]:
    """Duration (seconds) of the most recent backup run for a schedule."""
    if not schedule_id:
        return None
    for entry in backup_store.load_history():
        if entry.get("schedule_id") == schedule_id:
            value = entry.get("duration_seconds")
            if isinstance(value, (int, float)):
                return float(value)
            return None
    return None


def backup_tasks() -> list[dict]:
    """Unified records for every backup schedule (enabled or not)."""
    tasks: list[dict] = []
    for schedule in backup_store.load_schedules():
        public = backup_store.public_schedule(schedule)
        schedule_id = str(public.get("id") or "")
        tasks.append(
            {
                "id": f"backup:{schedule_id}",
                "name": public.get("name") or "Backup",
                "source": "backup",
                "enabled": bool(public.get("enabled", True)),
                "schedule": public.get("cron", ""),
                "next_run": public.get("next_run"),
                "last_result": public.get("last_status"),
                "last_run_at": public.get("last_run_at"),
                "duration_s": _duration_from_history(schedule_id),
                "detail": str(public.get("last_error") or "")[:300],
            }
        )
    return tasks


def cron_tasks(cron_jobs: Optional[list[dict]] = None) -> list[dict]:
    """Unified records for parsed EthOS-managed cron jobs.

    ``cron_jobs`` is the output of ``routers/cron.py::_parse_crontab`` (the
    service layer must not import routers, so the caller passes the jobs in).
    """
    tasks: list[dict] = []
    for job in cron_jobs or []:
        job_id = str(job.get("id") or "")
        enabled = bool(job.get("enabled", True))
        last = cron_runs.last_run(job_id) or {}
        next_run = None
        if enabled:
            try:
                next_run = cron_utils.next_run(str(job.get("schedule") or ""))
            except Exception:
                logger.debug("Could not compute next_run for cron job %s", job_id, exc_info=True)
        tasks.append(
            {
                "id": f"cron:{job_id}",
                "name": str(job.get("comment") or job.get("command") or job_id)[:120],
                "source": "cron",
                "enabled": enabled,
                "schedule": str(job.get("schedule") or ""),
                "next_run": next_run,
                "last_result": last.get("status"),
                "last_run_at": last.get("timestamp"),
                "duration_s": last.get("duration_s"),
                "detail": "",
            }
        )
    return tasks


def list_tasks(cron_jobs: Optional[list[dict]] = None) -> list[dict]:
    """Backup schedules first, then cron jobs — the ``GET /api/tasks`` payload."""
    tasks = backup_tasks()
    tasks.extend(cron_tasks(cron_jobs))
    return tasks
