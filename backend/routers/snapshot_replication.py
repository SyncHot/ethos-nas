"""Router for snapshot replication parity."""

import asyncio
import logging
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import share_snapshot_replication as repl
from backend.services import share_snapshots

logger = logging.getLogger("ethos-nas.routers.snapshot_replication")
router = APIRouter(dependencies=[Depends(require_admin)])

class PeerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535, default=22)
    user: str = Field(min_length=1, max_length=64)
    ssh_key: str = Field(min_length=1)
    model_config = {"extra": "forbid"}

class ReplicateRequest(BaseModel):
    snapshot_id: str = Field(min_length=1)
    peer_id: str = Field(min_length=1)

def _actor(request: Request) -> str:
    user = getattr(request.state, "current_user", None) or {}
    return str(user.get("username") or "")

@router.get("/peers")
async def list_peers_endpoint():
    peers = await asyncio.to_thread(repl.list_peers)
    return {"ok": True, "peers": peers}

@router.post("/peers")
async def create_peer(body: PeerCreate, request: Request):
    actor = _actor(request)
    try:
        peer = await asyncio.to_thread(repl.add_peer, body.name, body.host, body.port, body.user, body.ssh_key, actor)
    except Exception as exc:
        logger.error("Peer creation failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Peer creation failed")
    return {"ok": True, "peer": peer}

@router.delete("/peers/{peer_id}")
async def delete_peer_endpoint(peer_id: str, request: Request):
    actor = _actor(request)
    try:
        res = await asyncio.to_thread(repl.delete_peer, peer_id, actor)
    except KeyError:
        raise HTTPException(status_code=404, detail="Peer not found")
    except Exception as exc:
        logger.error("Peer deletion failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Peer deletion failed")
    return res

@router.get("/jobs")
async def list_jobs_endpoint():
    jobs = await asyncio.to_thread(repl.list_jobs)
    return {"ok": True, "jobs": jobs}

@router.post("/replicate")
async def replicate_snapshot_endpoint(body: ReplicateRequest, request: Request):
    actor = _actor(request)
    try:
        res = await asyncio.to_thread(repl.replicate_snapshot, body.snapshot_id, body.peer_id, actor)
    except share_snapshots.SnapshotError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)
    except KeyError:
        raise HTTPException(status_code=404, detail="Peer not found")
    except Exception as exc:
        logger.error("Replication failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Replication failed")
    return res