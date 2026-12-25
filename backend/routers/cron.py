"""EthOS NAS — Cron Job Manager Router

REST:
- GET    /api/cron              — list all cron jobs from crontab (+ last_run)
- POST   /api/cron              — add a new cron job
- PUT    /api/cron/{job_id}     — update an existing cron job
- DELETE /api/cron/{job_id}     — remove a cron job
- GET    /api/cron/{job_id}/runs — recent execution history for a job (#334)
- POST   /api/cron/{job_id}/run  — execute the job now and record the result (#334)

Uses ``crontab -l`` and ``crontab -`` to read/write the user crontab.
Each managed job is tagged with ``# ETHOS-CRON:{job_id}:{enabled}`` in the crontab.
Jobs created/updated through the API are scheduled through the logging wrapper
(:mod:`backend.services.cron_runner`) so scheduled runs land in the execution
history stored by :mod:`backend.services.cron_runs` (#334).
"""

import asyncio, json, logging, re, uuid, subprocess, shlex, tempfile, sys
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.config import settings
from backend.routers.auth import require_admin
from backend.services import cron_runs, cron_schedule

logger = logging.getLogger("ethos-nas.routers.cron")
# Cron entries execute arbitrary commands as the service user — admin-only.
router = APIRouter(dependencies=[Depends(require_admin)])

# Every handler is a read-modify-write of a single crontab. Without a lock two
# concurrent requests read the same text and the second write silently drops the
# first job — and `crontab -l/-` are subprocess calls that must not run on the
# event loop (each can block for up to 10 s).
_CRON_LOCK = asyncio.Lock()

# Timeout for the `crontab -` write (#494). Module-level so the regression test
# can shorten it; subprocess.run kills the child when it fires.
_CRONTAB_TIMEOUT = 10

# Shown when `crontab -` fails. The two realistic causes on an EthOS install are
# a missing cron package or a service user without crontab group membership
# (#88) — name both instead of a bare "Failed to write crontab".
_CRON_WRITE_FAILED = (
    "Failed to write crontab — check that the cron package is installed and "
    "the service user is in the crontab group (see docs/service-user.md)"
)

# ── Models ────────────────────────────────────────────────────────────────────


class CronJobCreate(BaseModel):
    schedule: str  # e.g. "0 2 * * *"
    command: str  # e.g. "/usr/bin/backup.sh"
    comment: str = ""
    enabled: bool = True
    model_config = {"extra": "forbid"}


class CronJobUpdate(BaseModel):
    schedule: Optional[str] = None
    command: Optional[str] = None
    comment: Optional[str] = None
    enabled: Optional[bool] = None
    model_config = {"extra": "forbid"}


# ── Crontab parsing ───────────────────────────────────────────────────────────

_CRON_LINE_RE = re.compile(
    r"^(?P<schedule>(?:[0-9*,/\-]+|@(?:reboot|yearly|annually|monthly|weekly|daily|midnight|hourly))\s+"
    r"(?:[0-9*,/\-]+\s+){3,4}[0-9*,/\-]+)"
    r"\s+(?P<command>.+)$"
)

_ETHOS_MARKER_RE = re.compile(r"^#\s*ETHOS-CRON:(?P<job_id>[a-f0-9\-]+):(?P<enabled>true|false)$")
_ETHOS_MARKER_FMT = lambda job_id, enabled: f"# ETHOS-CRON:{job_id}:{'true' if enabled else 'false'}"

# A managed job scheduled through the logging wrapper (#334). The crontab line
# carries only the job id — the real command lives in the cron_runs store.
_RUNNER_CMD_RE = re.compile(r"cron_runner\.py\s+(?P<job_id>[a-f0-9\-]+)\s*$")


def _runner_command(job_id: str) -> str:
    """The crontab command line that fires `job_id` through the wrapper.

    Cron runs with a minimal environment and an arbitrary cwd, so the line is
    fully absolute: interpreter, script path and ``ETHOS_DATA_DIR`` (the same
    data dir the service uses — the wrapper must write its run record there).
    """
    script = Path(__file__).resolve().parents[1] / "services" / "cron_runner.py"
    python = sys.executable or "python3"
    return " ".join(
        [
            f"ETHOS_DATA_DIR={shlex.quote(str(settings.DATA_DIR))}",
            shlex.quote(python),
            shlex.quote(str(script)),
            job_id,
        ]
    )


def _read_crontab() -> str:
    """Return the crontab text, or empty string if no crontab exists."""
    try:
        result = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            # rstrip so the trailing newline of `crontab -l` output doesn't
            # turn into an extra blank line on every read/write round-trip.
            return result.stdout.rstrip("\n")
        # crontab -l exits 1 when no crontab is installed
        return ""
    except FileNotFoundError:
        logger.warning("crontab command not found — is cron installed?")
        return ""
    except Exception as exc:
        logger.debug("crontab -l error: %s", exc)
        return ""


def _write_crontab(content: str) -> bool:
    """Write content to the user crontab. Returns True on success."""
    try:
        # subprocess.run kills the child on timeout (#494). Popen.communicate
        # (timeout=...) does NOT — it left `crontab -` alive holding its stdin
        # pipe, leaking one process per timeout.
        result = subprocess.run(
            ["crontab", "-"],
            input=content,
            capture_output=True,
            text=True,
            timeout=_CRONTAB_TIMEOUT,
        )
        if result.returncode != 0:
            logger.error("crontab write failed: %s", result.stderr)
            return False
        return True
    except FileNotFoundError:
        logger.warning("crontab command not found")
        return False
    except Exception as exc:
        # Includes subprocess.TimeoutExpired — run() already killed the child.
        logger.error("crontab write error: %s", exc)
        return False


def _parse_crontab(text: str) -> list[dict]:
    """Parse crontab text into a list of job dicts.

    EthOS-managed jobs have an # ETHOS-CRON:... marker comment before them.
    Non-managed lines (comments, env vars, blank lines) are preserved as-is.
    """
    jobs = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        marker_match = _ETHOS_MARKER_RE.match(line.strip())
        if marker_match:
            # Managed job — next line should be the cron expression
            job_id = marker_match.group("job_id")
            enabled = marker_match.group("enabled") == "true"
            i += 1
            if i < len(lines):
                cron_line = lines[i].strip()
                # Disabled jobs are stored with their line commented out so the
                # cron daemon skips them — strip that prefix before matching.
                if cron_line.startswith("#"):
                    cron_line = cron_line.lstrip("#").lstrip()
                cron_match = _CRON_LINE_RE.match(cron_line)
                if cron_match:
                    # Comment lives on its own line above the marker (if any).
                    comment = ""
                    j = i - 2
                    while j >= 0:
                        prev = lines[j].strip()
                        if prev.startswith("#") and not _ETHOS_MARKER_RE.match(prev):
                            comment = prev.lstrip("#").lstrip().strip()
                            break
                        elif prev == "":
                            j -= 1
                            continue
                        else:
                            # Non-comment, non-blank line — stop looking
                            break
                    # NOTE: no '#' splitting of the command — cron passes the
                    # whole line to a shell, so '#' inside commands is legal
                    # and must survive round-trips intact.
                    cmd = cron_match.group("command").strip()
                    sched = cron_match.group("schedule").strip()
                    # Wrapper-scheduled jobs (#334): the crontab line only
                    # carries the job id; recover the real command from the
                    # store. Missing entry (legacy/unwrapped, lost store) →
                    # empty command and "no runs yet".
                    runner_match = _RUNNER_CMD_RE.search(cmd)
                    if runner_match:
                        cmd = cron_runs.get_command(job_id) or ""
                    jobs.append(
                        {
                            "id": job_id,
                            "schedule": sched,
                            "command": cmd,
                            "comment": comment,
                            "enabled": enabled,
                            "wrapped": bool(runner_match),
                        }
                    )
        i += 1
    return jobs


def _serialize_crontab(text: str, jobs: list[dict]) -> str:
    """Rewrite crontab text, replacing all EthOS-managed job blocks.

    Lines not managed by EthOS are kept unchanged. A managed block is the
    marker line + its cron line + (when present) the comment line directly
    above it — removing all three keeps repeated updates idempotent instead
    of duplicating comments on every save.
    """
    lines = text.split("\n")
    skip: set[int] = set()
    i = 0
    while i < len(lines):
        if _ETHOS_MARKER_RE.match(lines[i].strip()):
            marker_idx = i
            cron_idx = i + 1 if i + 1 < len(lines) else None
            comment_idx: Optional[int] = None
            j = marker_idx - 1
            while j >= 0 and lines[j].strip() == "":
                j -= 1
            if j >= 0:
                prev = lines[j].strip()
                if prev.startswith("#") and not _ETHOS_MARKER_RE.match(prev):
                    comment_idx = j
            skip.add(marker_idx)
            if cron_idx is not None:
                skip.add(cron_idx)
            if comment_idx is not None:
                skip.add(comment_idx)
            i += 2
            continue
        i += 1
    new_lines = [ln for idx, ln in enumerate(lines) if idx not in skip]

    # Append all managed jobs at the end
    for job in jobs:
        sched = job["schedule"].strip()
        cmd = job["command"].strip()
        comment = (job.get("comment") or "").strip()
        enabled = job.get("enabled", True)

        # Jobs whose command is recorded in the cron_runs store fire through
        # the logging wrapper (#334); everything else keeps its raw line.
        if cron_runs.get_command(job["id"]):
            cmd = _runner_command(job["id"])

        if comment:
            new_lines.append(f"# {comment}")
        new_lines.append(_ETHOS_MARKER_FMT(job["id"], enabled))
        cron_line = f"{sched} {cmd}"
        # Disabled jobs are commented out so the cron daemon skips them.
        new_lines.append(cron_line if enabled else f"# {cron_line}")

    new_lines.append("")  # trailing newline
    return "\n".join(new_lines)


# ── API endpoints ─────────────────────────────────────────────────────────────


@router.get("")
async def list_cron_jobs() -> list[dict]:
    """List all EthOS-managed cron jobs from the user crontab.

    Each job also carries ``description`` (human wording), ``next_run``
    (ISO timestamp, ``None`` for ``@reboot`` or an unparseable legacy entry)
    and ``last_run`` (most recent execution record or ``None``, #334).
    """
    text = await asyncio.to_thread(_read_crontab)
    jobs = _parse_crontab(text)
    for job in jobs:
        runs = cron_schedule.next_runs(job.get("schedule", ""), 1)
        job["description"] = cron_schedule.describe(job.get("schedule", ""))
        job["next_run"] = runs[0].isoformat() if runs else None
        job["last_run"] = cron_runs.last_run(job["id"])
    return jobs


@router.get("/preview")
async def preview_schedule(schedule: str = "", count: int = 3) -> dict:
    """Validate a schedule and return its human wording plus next runs.

    The editor calls this while the user types; an invalid expression returns
    ``ok: false`` with the reason instead of writing a job that never fires.
    """
    try:
        cron_schedule.validate(schedule)
    except ValueError as exc:
        return {"ok": False, "detail": str(exc), "schedule": schedule}
    runs = cron_schedule.next_runs(schedule, count)
    return {
        "ok": True,
        "schedule": schedule.strip(),
        "description": cron_schedule.describe(schedule),
        "next_runs": [run.isoformat() for run in runs],
        "reboot_only": schedule.strip() == cron_schedule.REBOOT,
    }


@router.post("")
async def add_cron_job(body: CronJobCreate) -> dict:
    """Add a new cron job to the user crontab."""
    try:
        cron_schedule.validate(body.schedule)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid schedule: {exc}") from exc
    if not body.command or not body.command.strip():
        raise HTTPException(status_code=400, detail="Command is required")

    new_job = {
        "id": str(uuid.uuid4()),
        "schedule": body.schedule.strip(),
        "command": body.command.strip(),
        "comment": body.comment.strip(),
        "enabled": body.enabled,
    }

    # Record the command BEFORE serializing so the crontab line fires through
    # the logging wrapper (#334); roll the record back if the write fails.
    cron_runs.set_command(new_job["id"], new_job["command"])

    async with _CRON_LOCK:
        text = await asyncio.to_thread(_read_crontab)
        jobs = _parse_crontab(text)
        jobs.append(new_job)
        new_text = _serialize_crontab(text, jobs)
        if not await asyncio.to_thread(_write_crontab, new_text):
            cron_runs.remove_job(new_job["id"])
            raise HTTPException(status_code=500, detail=_CRON_WRITE_FAILED)

    logger.info("Added cron job %s: %s", new_job["id"], new_job["command"])
    return new_job


@router.put("/{job_id}")
async def update_cron_job(job_id: str, body: CronJobUpdate) -> dict:
    """Update an existing cron job by ID."""
    async with _CRON_LOCK:
        text = await asyncio.to_thread(_read_crontab)
        jobs = _parse_crontab(text)

        found = None
        for job in jobs:
            if job["id"] == job_id:
                found = job
                break

        if not found:
            raise HTTPException(status_code=404, detail=f"Cron job {job_id} not found")

        old_command = found["command"]
        if body.schedule is not None:
            try:
                cron_schedule.validate(body.schedule)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid schedule: {exc}") from exc
            found["schedule"] = body.schedule.strip()
        if body.command is not None:
            found["command"] = body.command.strip()
        if body.comment is not None:
            found["comment"] = body.comment.strip()
        if body.enabled is not None:
            found["enabled"] = body.enabled

        # Any update wraps the job: record the (possibly new) command BEFORE
        # serializing so the crontab line fires through the wrapper (#334);
        # roll back if the write fails.
        cron_runs.set_command(job_id, found["command"])

        new_text = _serialize_crontab(text, jobs)
        if not await asyncio.to_thread(_write_crontab, new_text):
            cron_runs.set_command(job_id, old_command)
            raise HTTPException(status_code=500, detail=_CRON_WRITE_FAILED)

    logger.info("Updated cron job %s", job_id)
    return found


@router.delete("/{job_id}")
async def delete_cron_job(job_id: str) -> dict:
    """Remove a cron job by ID."""
    async with _CRON_LOCK:
        text = await asyncio.to_thread(_read_crontab)
        jobs = _parse_crontab(text)

        before = len(jobs)
        jobs = [j for j in jobs if j["id"] != job_id]

        if len(jobs) == before:
            raise HTTPException(status_code=404, detail=f"Cron job {job_id} not found")

        new_text = _serialize_crontab(text, jobs)
        if not await asyncio.to_thread(_write_crontab, new_text):
            raise HTTPException(status_code=500, detail=_CRON_WRITE_FAILED)

    cron_runs.remove_job(job_id)

    logger.info("Deleted cron job %s", job_id)
    return {"ok": True, "deleted": job_id}


@router.get("/{job_id}/runs")
async def list_cron_runs(job_id: str, limit: int = 20) -> dict:
    """Recent execution history for a managed job, newest first (#334)."""
    text = await asyncio.to_thread(_read_crontab)
    jobs = _parse_crontab(text)
    if not any(j["id"] == job_id for j in jobs):
        raise HTTPException(status_code=404, detail=f"Cron job {job_id} not found")
    return {"job_id": job_id, "runs": cron_runs.history(job_id, limit)}


@router.post("/{job_id}/run")
async def run_cron_job_now(job_id: str) -> dict:
    """Execute the job command now and record the result (#334).

    Runs as the service user through ``sh -c`` (argument list), captures
    truncated stdout/stderr, exit code and duration, persists the run record
    and returns it. Admin-only via the router dependency.
    """
    text = await asyncio.to_thread(_read_crontab)
    jobs = _parse_crontab(text)
    job = next((j for j in jobs if j["id"] == job_id), None)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Cron job {job_id} not found")

    command = cron_runs.get_command(job_id) or (job.get("command") or "")
    if not command.strip():
        raise HTTPException(
            status_code=400,
            detail="No command recorded for this job — re-save it through the API to enable runs",
        )

    record = await asyncio.to_thread(cron_runs.run_job, job_id, command, "manual")
    logger.info("Run-now requested for cron job %s (exit=%s)", job_id, record.get("exit_code"))
    return record
