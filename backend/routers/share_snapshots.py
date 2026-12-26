"""EthOS NAS — Share Snapshots Router (ethos-os-release#59)

REST (every endpoint admin-only — ``require_admin`` at router level, so no
per-route authZ regex can be missed):

- GET    /api/snapshots                — list share snapshots + schedule
- POST   /api/snapshots                — create a point-in-time snapshot {key, note}
- DELETE /api/snapshots/{snapshot_id}  — delete one snapshot
- POST   /api/snapshots/{snapshot_id}/restore — copy the tree back (confirm required)
- GET    /api/snapshots/schedule       — read the schedule/retention policy
- PUT    /api/snapshots/schedule       — update it {enabled, cron, keep_count, keep_days}

"Share" = a top-level folder under the shared roots (Storage → Shares tab),
key ``<root-name>/<folder>``. Backends: read-only btrfs subvolume snapshots
where available, hardlink snapshots elsewhere (services/share_snapshots.py).
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import share_snapshots

logger = logging.getLogger("ethos-nas.routers.share_snapshots")

router = APIRouter(dependencies=[Depends(require_admin)])


class SnapshotCreate(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=200)
    model_config = {"extra": "forbid"}


class RestoreRequest(BaseModel):
    confirm: bool = False
    model_config = {"extra": "forbid"}


class ScheduleUpdate(BaseModel):
    enabled: bool
    cron: str = Field(min_length=5, max_length=64)
    keep_count: int = Field(default=7, ge=0, le=365)
    keep_days: int = Field(default=0, ge=0, le=3650)
    model_config = {"extra": "forbid"}


def _actor(request: Request) -> str:
    user = getattr(request.state, "current_user", None) or {}
    return str(user.get("username") or "")


def _http_error(exc: share_snapshots.SnapshotError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("")
async def list_snapshots() -> dict:
    """All share snapshots (newest first) plus the schedule/retention policy."""
    try:
        snapshots = await asyncio.to_thread(share_snapshots.list_snapshots)
        schedule = await asyncio.to_thread(share_snapshots.get_schedule)
    except Exception:
        logger.error("Share snapshot listing failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list snapshots") from None
    return {"ok": True, "snapshots": snapshots, "schedule": schedule}


@router.post("")
async def create_snapshot(body: SnapshotCreate, request: Request) -> dict:
    """Create one point-in-time snapshot of a shared folder."""
    actor = _actor(request)
    try:
        entry = await asyncio.to_thread(share_snapshots.create_snapshot, body.key, actor, body.note)
    except share_snapshots.SnapshotError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Share snapshot creation failed for %r", body.key, exc_info=True)
        raise HTTPException(status_code=500, detail="Snapshot creation failed") from None
    logger.info("Snapshot %s of %s created by %s", entry["id"], body.key, actor or "unknown")
    return {"ok": True, "snapshot": entry}


# Static /schedule routes must be registered before the /{snapshot_id} ones.
@router.get("/schedule")
async def read_schedule() -> dict:
    try:
        schedule = await asyncio.to_thread(share_snapshots.get_schedule)
    except Exception:
        logger.error("Share snapshot schedule read failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to read schedule") from None
    return {"ok": True, "schedule": schedule}


@router.put("/schedule")
async def update_schedule(body: ScheduleUpdate, request: Request) -> dict:
    actor = _actor(request)
    try:
        schedule = await asyncio.to_thread(
            share_snapshots.set_schedule, body.enabled, body.cron, body.keep_count, body.keep_days, actor
        )
    except share_snapshots.SnapshotError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Share snapshot schedule update failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update schedule") from None
    return {"ok": True, "schedule": schedule}


@router.delete("/{snapshot_id}")
async def delete_snapshot(snapshot_id: str, request: Request) -> dict:
    actor = _actor(request)
    try:
        result = await asyncio.to_thread(share_snapshots.delete_snapshot, snapshot_id, actor)
    except share_snapshots.SnapshotError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Share snapshot delete failed for %r", snapshot_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Snapshot deletion failed") from None
    return result


@router.post("/{snapshot_id}/restore")
async def restore_snapshot(snapshot_id: str, body: RestoreRequest, request: Request) -> dict:
    """Copy a snapshot's tree back into its share — explicit confirm required."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Restore requires confirm=true")
    actor = _actor(request)
    try:
        result = await asyncio.to_thread(share_snapshots.restore_snapshot, snapshot_id, actor)
    except share_snapshots.SnapshotError as exc:
        raise _http_error(exc) from None
    except Exception:
        logger.error("Share snapshot restore failed for %r", snapshot_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Restore failed") from None
    return result
