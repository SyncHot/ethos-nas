"""Fleet dashboard API.

Endpoints:
GET  /api/fleet/nodes          — list nodes, drift report
POST /api/fleet/nodes/register — manual registration (admin)
DELETE /api/fleet/nodes/{id}   — remove node (admin)
"""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import fleet_service

router = APIRouter()


class NodeRegisterBody(BaseModel):
    hostname: str
    address: str
    port: int = 9000
    version: str = ""


@router.get("/nodes")
async def get_nodes() -> dict[str, Any]:
    """Return fleet nodes roll-up.

    Discovery is performed with a short cache; use `refresh` param via a separate
    endpoint if needed. For now we rely on the service's cached discovery.
    """
    # Run refresh in thread to avoid blocking; discovery uses subprocess
    result = await asyncio.to_thread(fleet_service.refresh_fleet_nodes, force=False)
    return result


@router.post("/nodes/register")
async def register_node(body: NodeRegisterBody, _=Depends(require_admin)) -> dict[str, Any]:
    """Manually register a fleet node (admin only)."""
    if not body.hostname or not body.address:
        raise HTTPException(status_code=400, detail="hostname and address required")
    res = await asyncio.to_thread(
        fleet_service.register_node,
        body.hostname,
        body.address,
        body.port,
        body.version,
    )
    return res


@router.delete("/nodes/{node_id}")
async def delete_node(node_id: str, _=Depends(require_admin)) -> dict[str, Any]:
    """Remove a manually registered node."""
    res = await asyncio.to_thread(fleet_service.unregister_node, node_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail="node not found")
    return res


@router.post("/nodes/refresh")
async def refresh_nodes() -> dict[str, Any]:
    """Force a fresh mDNS discovery and return updated fleet."""
    result = await asyncio.to_thread(fleet_service.refresh_fleet_nodes, force=True)
    return result