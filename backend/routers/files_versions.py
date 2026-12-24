"""EthOS NAS — Files Versions Router (HTTP endpoints)

REST:
- GET  /api/files/versions          — snapshot versions of one file (#452)
- POST /api/files/versions/restore  — copy a stored version back next to it

"Previous versions" for File Station, read from the generations Backup Manager
v2 already writes (services/file_versions.py). Read-only against the backup
destination: this router never mutates snapshots, and every path passes
``path_scope.sanitize`` so a user can only enumerate/restore versions of files
inside their own scope.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from backend.models import FileVersionRestoreRequest
from backend.services import file_versions, path_scope
from backend.services.files_service import broadcast_mutation

logger = logging.getLogger("ethos-nas.routers.files_versions")

# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06).
_scope_request = path_scope.scope_request

router = APIRouter(dependencies=[Depends(_scope_request)])


def _sanitize(path: str) -> str:
    """Resolve to an absolute path and enforce the per-identity scope."""
    return path_scope.sanitize(path)


@router.get("/versions")
async def get_versions(path: str = Query(...)) -> dict:
    """Snapshot versions of ``path``, newest first.

    A missing file is *not* an error: restoring a since-deleted file is the
    main use case, so the listing simply comes back empty when no snapshot
    covers the path (or the file never existed).
    """
    abs_path = _sanitize(path)
    try:
        versions = await asyncio.to_thread(file_versions.list_versions, abs_path)
    except Exception as exc:
        logger.error("File versions listing failed for %s: %s", abs_path, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Version lookup failed: {exc}") from exc
    return {"ok": True, "path": abs_path, "versions": versions}


@router.post("/versions/restore")
async def restore_version(body: FileVersionRestoreRequest, request: Request) -> dict:
    """Copy one snapshot version back next to the current file."""
    abs_path = _sanitize(body.path)
    try:
        dest = await asyncio.to_thread(file_versions.restore_version, abs_path, body.schedule_id, body.generation)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("File version restore failed for %s: %s", abs_path, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Restore failed: {exc}") from exc
    broadcast_mutation("create", os.path.dirname(dest), [{"name": os.path.basename(dest)}])
    logger.info("Restored file version %s/%s → %s", body.schedule_id, body.generation, dest)
    return {"ok": True, "restored_to": dest}
