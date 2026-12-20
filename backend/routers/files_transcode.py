"""EthOS NAS — Files Transcode Router (HTTP endpoints)

REST:
- GET  /api/files/transcode-status?path&height — transcode job status
- GET  /api/files/transcode-stream?path&height — serve the H.264 output (Range-capable)
- POST /api/files/transcode?path&height        — start H.264 transcode for browser playback

Split from routers/files.py (#202, parent #23). Behavior is identical to the
former in-file implementation: the ffmpeg worker and job registry live in
services/transcode.py, cache freshness in services/media_cache.py; these
endpoints stay thin and read-scope every path (received shares may transcode).
"""

import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse

from backend.services import path_scope
from backend.services import transcode
from backend.services.thumbnails import _VIDEO_EXTS

logger = logging.getLogger("ethos-nas.routers.files_transcode")

# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06). Read-only endpoints use
# sanitize_read so a received share can start/read a transcode.
_scope_request = path_scope.scope_request


def _sanitize_read(path: str) -> str:
    """Scope check for read-only endpoints, including received shares."""
    return path_scope.sanitize_read(path)


router = APIRouter(dependencies=[Depends(_scope_request)])


# ── Transcode (H.264 remux for browser playback) ─────────────────────────────
# The ffmpeg worker and the job registry live in services/transcode.py.


@router.get("/transcode-status")
async def transcode_status(path: str = Query(...), height: int = Query(720, ge=360, le=1080)) -> dict:
    """Report status of the H.264 transcode for a video file."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return transcode.status_payload(abs_path, height)


@router.get("/transcode-stream")
async def transcode_stream(path: str = Query(...), height: int = Query(720, ge=360, le=1080)):
    """Serve the H.264 transcoded file (Range-capable) for browser playback.

    The player should poll ``/transcode-status`` until ``done`` before
    requesting this — a partially written file is not Range-stable, so while
    the job runs we return 202 + Retry-After instead of streaming garbage.
    """
    abs_path = _sanitize_read(path)
    if transcode.output_is_fresh(abs_path, height):
        return FileResponse(str(transcode.output_file(abs_path, height)), media_type="video/mp4")
    running = transcode.active(abs_path)
    if running is None:
        # Stale or missing output with no active job — nothing to stream.
        raise HTTPException(status_code=404, detail="No transcode available")
    return Response(
        status_code=202,
        headers={"Retry-After": "5", "X-Transcode-Status": running},
    )


@router.post("/transcode")
async def start_transcode(path: str = Query(...), height: int = Query(720, ge=360, le=1080)) -> dict:
    """Start (or report) an H.264 transcode so the browser can play the file.

    Browsers cannot decode HEVC/AV1 8K streams; transcoding to H.264 ≤1080p
    makes any video playable in the built-in player. One job at a time —
    concurrent requests for other files are queued by the semaphore and
    reported as ``queued``. Transcoding only reads the source and writes a
    cache file, so a received share may use it.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    ext = Path(abs_path).suffix.lower()
    if ext not in _VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Not a supported video format")
    return await transcode.start(abs_path, height)
