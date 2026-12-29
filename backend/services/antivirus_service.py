"""On-access antivirus hook for uploads and share writes.

Calls the ethos-antivirus package via its HTTP API to enqueue an async scan
job for a newly written file. Degrades gracefully when the package is
unavailable.
"""

import asyncio
import logging
from typing import Optional

import httpx

from backend.services import notifications_service

logger = logging.getLogger("ethos-nas.services.antivirus")
AV_HOST = "127.0.0.1"
AV_PORT = 8092
AV_BASE = f"http://{AV_HOST}:{AV_PORT}"
AV_TIMEOUT = 5.0
MAX_SCAN_SIZE_MB = 100  # perf guard
SCAN_QUEUE = asyncio.Queue()

async def _av_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=AV_TIMEOUT, follow_redirects=True)

async def is_av_available() -> bool:
    """Return True if the antivirus UI API answers /api/health."""
    try:
        async with _av_client() as client:
            r = await client.get(f"{AV_BASE}/api/health")
            if r.status_code in (200, 503):
                # 503 means starting, still considered available for degrade
                return True
            return False
    except Exception:
        return False

async def trigger_scan(path: str, size_bytes: int = 0) -> Optional[str]:
    """Enqueue an on-access scan for *path* if AV is up and size permits.

    Returns the job id or None when skipped/degraded.
    """
    if size_bytes > 0 and size_bytes > MAX_SCAN_SIZE_MB * 1024 * 1024:
        logger.info("AV on-access skip (size guard) %s %d bytes", path, size_bytes)
        return None

    if not await is_av_available():
        logger.warning("AV on-access degraded: service unavailable for %s", path)
        # Optionally emit a banner notification
        await notifications_service.emit_event(
            kind="av_degraded",
            title="Antivirus unavailable",
            message=f"On-access scan skipped for {path}: antivirus service not reachable.",
            source="antivirus",
        )
        return None

    try:
        async with _av_client() as client:
            payload = {"paths": [path], "trigger": "on-access"}
            r = await client.post(f"{AV_BASE}/api/scan", json=payload)
            r.raise_for_status()
            data = r.json()
            job_id = data.get("job_id")
            logger.info("AV on-access scan enqueued %s job %s", path, job_id)
            # Track queue metrics
            await SCAN_QUEUE.put({"job_id": job_id, "path": path, "size": size_bytes})
            return job_id
    except Exception as exc:
        logger.warning("AV on-access trigger failed for %s: %s", path, exc, exc_info=True)
        await notifications_service.emit_event(
            kind="av_error",
            title="Antivirus scan failed",
            message=f"Could not start scan for {path}: {exc}",
            source="antivirus",
        )
        return None

async def poll_scan_result(job_id: str, timeout: float = 30.0):
    """Poll the scan job until finished or timeout. Returns result dict."""
    try:
        async with _av_client() as client:
            deadline = asyncio.get_event_loop().time() + timeout
            while True:
                r = await client.get(f"{AV_BASE}/api/scan/{job_id}")
                r.raise_for_status()
                data = r.json()
                state = data.get("state")
                if state in ("done", "cancelled", "failed"):
                    return data
                if asyncio.get_event_loop().time() > deadline:
                    logger.warning("AV on-access poll timeout for job %s", job_id)
                    return data
                await asyncio.sleep(1.0)
    except Exception as exc:
        logger.error("AV on-access poll error for job %s: %s", job_id, exc)
        return None

async def handle_scan_outcome(job_id: str, path: str, username: str):
    """Check scan result and quarantine/block infected file."""
    result = await poll_scan_result(job_id, timeout=30.0)
    if not result:
        return
    infected = result.get("result", {}).get("infected", [])
    if infected:
        # Block / quarantine: remove file and notify
        import os
        try:
            os.remove(path)
            logger.warning("AV on-access blocked infected file %s", path)
            await notifications_service.emit_event(
                kind="av_block",
                title="Infected file blocked",
                message=f"File {path} was removed after antivirus detection.",
                source="antivirus",
                users=[username],
            )
        except FileNotFoundError:
            logger.warning("AV on-access file already gone %s", path)
        except Exception as exc:
            logger.error("AV on-access removal failed for %s: %s", path, exc)

def get_queue_metrics():
    """Return simple queue stats for UI."""
    # In a real implementation this would be persisted; for now return size.
    return {"queued": SCAN_QUEUE.qsize()}