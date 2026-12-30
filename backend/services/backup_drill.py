"""Backup restore drill and health report.

Monthly drill: mount latest generation, sample-checksum, produce HTML/CSV report,
archive it and notify via notification_delivery.
"""

import asyncio
import csv
import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from backend.config import settings
from backend.services import backup_layout, backup_store
from backend.services.backup_proc import OperationHandle
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.backup_drill")

DRILL_DIR = settings.DATA_DIR / "backup_drills"
REPORTS_PER_SCHEDULE = 24  # keep last 2 years

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)

def _latest_generation(schedule: dict) -> Optional[str]:
    try:
        gens = backup_layout.list_generations(schedule)
    except Exception:
        logger.warning("Could not list generations for %s", schedule.get("id"), exc_info=True)
        return None
    if not gens:
        return None
    # pick newest by name (timestamp)
    gens_sorted = sorted(gens, key=lambda g: str(g.get("generation", "")) or "", reverse=True)
    return gens_sorted[0].get("generation") if gens_sorted else None

def _sample_files(gen_dir: str, max_files: int = 20) -> list[tuple[str, str]]:
    """Return list of (relative_path, sha256) for up to max_files."""
    result = []
    data_dir = os.path.join(gen_dir, "data")
    if not os.path.isdir(data_dir):
        # docker / packages layout
        # fallback: walk the whole gen dir
        root = gen_dir
    else:
        root = data_dir
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        # skip hidden/meta
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "lost+found"]
        for name in filenames:
            if name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            try:
                rel = os.path.relpath(full, root)
                h = hashlib.sha256()
                with open(full, "rb") as f:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        h.update(chunk)
                result.append((rel, h.hexdigest()))
                count += 1
                if count >= max_files:
                    return result
            except Exception:
                # unreadable file, skip
                continue
    return result

def _write_csv(schedule_id: str, run_at: str, sample: list[tuple[str, str]]) -> Path:
    dir_path = DRILL_DIR / schedule_id
    _ensure_dir(dir_path)
    fname = f"{run_at.replace(':','-')}.csv"
    path = dir_path / fname
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["relative_path", "sha256"])
        for rel, sha in sample:
            writer.writerow([rel, sha])
    return path

def _write_html(schedule_id: str, run_at: str, schedule: dict, generation: str, sample: list[tuple[str,str]]) -> Path:
    dir_path = DRILL_DIR / schedule_id
    _ensure_dir(dir_path)
    fname = f"{run_at.replace(':','-')}.html"
    path = dir_path / fname
    title = f"Drill report — {schedule.get('name','?')}"
    rows = "\n".join(
        f"<tr><td>{rel}</td><td><code>{sha}</code></td></tr>"
        for rel, sha in sample
    )
    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>{title}</h1>
<p>Generated at {run_at}</p>
<p>Schedule: {schedule.get('name','')} (id {schedule_id})</p>
<p>Generation: {generation or 'n/a'}</p>
<h2>Sample checksums ({len(sample)} files)</h2>
<table border="1" cellpadding="4" cellspacing="0">
<tr><th>Path</th><th>SHA256</th></tr>
{rows}
</table>
</body>
</html>"""
    path.write_text(html, encoding="utf-8")
    return path

def _prune_old(schedule_id: str) -> None:
    dir_path = DRILL_DIR / schedule_id
    if not dir_path.is_dir():
        return
    files = sorted(dir_path.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files[REPORTS_PER_SCHEDULE:]:
        try:
            f.unlink()
        except Exception:
            logger.debug("Could not prune %s", f, exc_info=True)

async def run_drill(schedule: dict, op: OperationHandle) -> dict:
    op.set_phase("drill", f"drill for {schedule.get('name','')}")
    schedule_id = schedule.get("id", "")
    run_at = _now_iso()
    generation = _latest_generation(schedule)
    if not generation:
        msg = "No generation found for drill"
        logger.warning(msg)
        emit_event("error", "Backup drill failed", f'"{schedule.get("name")}" — {msg}', source="backup")
        return {"status": "failed", "error": msg, "generation": None, "report_html": "", "report_csv": ""}
    gen_dir = backup_layout.generation_path(schedule, generation)
    if not os.path.isdir(gen_dir):
        msg = f"Generation dir missing: {gen_dir}"
        logger.warning(msg)
        emit_event("error", "Backup drill failed", f'"{schedule.get("name")}" — {msg}', source="backup")
        return {"status": "failed", "error": msg, "generation": generation, "report_html": "", "report_csv": ""}
    # sample checksum
    sample = await asyncio.to_thread(_sample_files, gen_dir, 20)
    # write reports
    html_path = await asyncio.to_thread(_write_html, schedule_id, run_at, schedule, generation, sample)
    csv_path = await asyncio.to_thread(_write_csv, schedule_id, run_at, sample)
    await asyncio.to_thread(_prune_old, schedule_id)
    # notification
    report_url = f"/api/backup/drills/{schedule_id}/reports"
    emit_event(
        "success",
        "Backup drill completed",
        f'"{schedule.get("name")}" generation {generation} — {len(sample)} files sampled. Report: {report_url}',
        source="backup",
    )
    logger.info("Drill completed for %s generation %s", schedule_id, generation)
    return {
        "status": "success",
        "generation": generation,
        "sample_count": len(sample),
        "report_html": str(html_path),
        "report_csv": str(csv_path),
        "checked_at": run_at,
    }