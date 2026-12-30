"""On-access antivirus hook for uploads and share writes.

Calls the ethos-antivirus package via its HTTP API to enqueue an async scan
job for a newly written file. Degrades gracefully when the package is
unavailable.
"""

import asyncio
import json
import logging
import urllib.request
import urllib.error
from typing import Optional

from backend.services import notifications_service

logger = logging.getLogger("ethos-nas.services.antivirus_service")
AV_HOST = "127.0.0.1"
AV_PORT = 8092
AV_BASE = f"http://{AV_HOST}:{AV_PORT}"
AV_TIMEOUT = 5.0
MAX_SCAN_SIZE_MB = 100  # perf guard
SCAN_QUEUE = asyncio.Queue()


def _http_get(url: str) -> tuple[int, dict]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=AV_TIMEOUT) as resp:
            body = resp.read().decode("utf-8")
            data = json.loads(body) if body else {}
            return resp.status, data
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}


def _http_post(url: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=AV_TIMEOUT) as resp:
            body = resp.read().decode("utf-8")
            data_out = json.loads(body) if body else {}
            return resp.status, data_out
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8")
            data_out = json.loads(body) if body else {}
        except Exception:
            data_out = {}
        return e.code, data_out
    except Exception:
        return 0, {}


async def is_av_available() -> bool:
    status, _ = await asyncio.to_thread(_http_get, f"{AV_BASE}/api/health")
    return status in (200, 503)


async def trigger_scan(path: str, size_bytes: int = 0) -> Optional[str]:
    if size_bytes > 0 and size_bytes > MAX_SCAN_SIZE_MB * 1024 * 1024:
        logger.info("AV on-access skip (size guard) %s %d bytes", path, size_bytes)
        return None
    if not await is_av_available():
        logger.warning("AV on-access degraded: service unavailable for %s", path)
        notifications_service.emit_event(
            kind="av_degraded",
            title="Antivirus unavailable",
            message=f"On-access scan skipped for {path}: antivirus service not reachable.",
            source="antivirus",
        )
        return None
    status, data = await asyncio.to_thread(_http_post, f"{AV_BASE}/api/scan", {"paths": [path], "trigger": "on-access"})
    if status in (202, 200):
        job_id = data.get("job_id")
        logger.info("AV on-access scan enqueued %s job %s", path, job_id)
        await SCAN_QUEUE.put({"job_id": job_id, "path": path, "size": size_bytes})
        return job_id
    logger.warning("AV on-access trigger failed for %s: status %s", path, status)
    return None


async def poll_scan_result(job_id: str, timeout: float = 30.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        status, data = await asyncio.to_thread(_http_get, f"{AV_BASE}/api/scan/{job_id}")
        if status == 200:
            state = data.get("state")
            if state in ("done", "cancelled", "failed"):
                return data
        if asyncio.get_event_loop().time() > deadline:
            logger.warning("AV on-access poll timeout for job %s", job_id)
            return data
        await asyncio.sleep(1.0)


async def handle_scan_outcome(job_id: str, path: str, username: str):
    result = await poll_scan_result(job_id, timeout=30.0)
    if not result:
        return
    infected = result.get("result", {}).get("infected", [])
    if infected:
        import os

        try:
            os.remove(path)
            logger.warning("AV on-access blocked infected file %s", path)
            notifications_service.emit_event(
                kind="av_block",
                title="Infected file blocked",
                message=f"File {path} was removed after antivirus detection.",
                source="antivirus",
                users=[username] if username else None,
            )
        except FileNotFoundError:
            logger.warning("AV on-access file already gone %s", path)
        except Exception as exc:
            logger.error("AV on-access removal failed for %s: %s", path, exc)


def get_queue_metrics():
    return {"queued": SCAN_QUEUE.qsize()}
