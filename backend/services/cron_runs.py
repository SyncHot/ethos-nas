"""EthOS NAS — cron execution history and the shared job executor (#334).

Host cron execution is privileged work (jobs run as the service user), so the
core API owns it: packages ship UI only and talk to these helpers over
loopback, exactly like ethos-shares over `/api/shares`.

Two pieces live here:

- a capped JSON store (`<DATA_DIR>/cron_runs.json`, json_store v1) holding,
  per managed job id, the command the logging wrapper executes plus the last
  ``MAX_RUNS_PER_JOB`` run records — no unbounded lists;
- :func:`run_job`, the single executor used by both the run-now endpoint and
  the crontab wrapper (:mod:`backend.services.cron_runner`): it runs the
  command through ``sh -c`` (argument list, never ``shell=True``), captures
  stdout/stderr truncated to ``MAX_OUTPUT_BYTES``, and appends a run record
  with exit code, duration and timestamp.

Run records are stored newest-first::

    {"version": 1, "jobs": {"<job_id>": {"command": "...", "runs": [record, ...]}}}
"""

from __future__ import annotations

import logging
import subprocess
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.cron_runs")

DATA_FILE = settings.DATA_DIR / "cron_runs.json"

SCHEMA_VERSION = 1
#: Keep at most this many run records per job (newest first).
MAX_RUNS_PER_JOB = 50
#: stdout/stderr are truncated to this many bytes per stream.
MAX_OUTPUT_BYTES = 64 * 1024
#: A run-now request blocks the HTTP worker while the command runs; past this
#: many seconds the process is killed and recorded as a timeout.
RUN_TIMEOUT_S = 900


def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "jobs": {}}


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION)


def _truncate(text: str) -> str:
    """Cut captured output to MAX_OUTPUT_BYTES, marking where it was cut."""
    data = text.encode("utf-8", errors="replace")
    if len(data) <= MAX_OUTPUT_BYTES:
        return text
    return data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") + "\n...[truncated]"


def set_command(job_id: str, command: str) -> None:
    """Record the command a managed job executes (called on add/update).

    This is what makes the crontab wrapper resolvable: the crontab line only
    carries the job id, the command lives here.
    """

    def _mutate(data: dict) -> None:
        entry = data.setdefault("jobs", {}).setdefault(job_id, {})
        entry["command"] = command
        entry.setdefault("runs", [])

    try:
        _STORE.update(_mutate)
    except Exception:
        logger.error("Could not persist cron command for job %s", job_id, exc_info=True)


def get_command(job_id: str) -> Optional[str]:
    """The command recorded for `job_id`, or None when unknown/unwrapped."""
    data = _STORE.load()
    entry = (data.get("jobs") or {}).get(job_id) or {}
    command = entry.get("command")
    return command if command else None


def remove_job(job_id: str) -> None:
    """Drop a job's record (command + history) after the job is deleted."""

    def _mutate(data: dict) -> None:
        (data.get("jobs") or {}).pop(job_id, None)

    try:
        _STORE.update(_mutate)
    except Exception:
        logger.error("Could not remove cron run record for job %s", job_id, exc_info=True)


def run_job(job_id: str, command: str, trigger: str = "manual") -> dict:
    """Run `command` now and append a run record. Returns the record.

    Used by ``POST /api/cron/{id}/run`` (trigger=manual) and by the crontab
    wrapper :mod:`backend.services.cron_runner` (trigger=schedule). The
    command goes through ``sh -c`` as an argument list — cron hands whole
    lines to a shell, so pipelines and redirects must keep working.
    """
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).isoformat()
    exit_code: Optional[int] = None
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT_S,
        )
        exit_code = proc.returncode
        stdout = _truncate(proc.stdout or "")
        stderr = _truncate(proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        exit_code = -1
        stdout = _truncate(
            (exc.stdout or b"").decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = f"timeout after {RUN_TIMEOUT_S}s"
        logger.error("Cron job %s timed out after %ss", job_id, RUN_TIMEOUT_S)
    except Exception as exc:
        exit_code = -1
        stderr = f"executor error: {exc}"
        logger.error("Cron job %s executor error", job_id, exc_info=True)

    duration_s = round(time.monotonic() - started, 3)
    record = {
        "id": str(uuid.uuid4()),
        "timestamp": timestamp,
        "trigger": trigger,
        "exit_code": exit_code,
        "status": "success" if exit_code == 0 else "failed",
        "duration_s": duration_s,
        "stdout": stdout,
        "stderr": stderr,
    }

    def _mutate(data: dict) -> None:
        entry = data.setdefault("jobs", {}).setdefault(job_id, {})
        runs = entry.setdefault("runs", [])
        runs.insert(0, record)
        if len(runs) > MAX_RUNS_PER_JOB:
            del runs[MAX_RUNS_PER_JOB:]

    try:
        _STORE.update(_mutate)
    except Exception:
        logger.error("Could not persist run record for cron job %s", job_id, exc_info=True)

    logger.info(
        "Cron job %s ran (%s): exit=%s duration=%.3fs",
        job_id,
        trigger,
        exit_code,
        duration_s,
    )
    return record


def last_run(job_id: str) -> Optional[dict]:
    """The most recent run record for `job_id` (without output bodies)."""
    data = _STORE.load()
    entry = (data.get("jobs") or {}).get(job_id) or {}
    runs = entry.get("runs") or []
    if not runs:
        return None
    newest = runs[0]
    return {
        "timestamp": newest.get("timestamp"),
        "exit_code": newest.get("exit_code"),
        "status": newest.get("status"),
        "duration_s": newest.get("duration_s"),
        "trigger": newest.get("trigger"),
    }


def history(job_id: str, limit: int = 20) -> list[dict]:
    """Recent run records for `job_id`, newest first (output bodies included)."""
    limit = max(1, min(int(limit), MAX_RUNS_PER_JOB))
    data = _STORE.load()
    entry = (data.get("jobs") or {}).get(job_id) or {}
    return list((entry.get("runs") or [])[:limit])
