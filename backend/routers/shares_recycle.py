"""Share recycle bin router.

REST:
- GET  /api/shares/recycle/{share_name}          — list items
- POST /api/shares/recycle/{share_name}/move     — move file to recycle (body path)
- POST /api/shares/recycle/{share_name}/restore  — restore item (body name)
- DELETE /api/shares/recycle/{share_name}        — empty recycle
- DELETE /api/shares/recycle/{share_name}/item/{name} — permanent delete
"""

import asyncio
import logging
from fastapi import APIRouter, Depends, HTTPException, Path as PathParam

logger = logging.getLogger("ethos-nas.routers.shares_recycle")
from pydantic import BaseModel

from backend.routers.auth import require_admin
from backend.services import share_recycle, path_scope

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

class MoveRequest(BaseModel):
    path: str

class RestoreRequest(BaseModel):
    name: str

@router.get("/recycle/{share_name}")
async def api_list_share_recycle(share_name: str = PathParam(...)):
    try:
        return await asyncio.to_thread(share_recycle.list_items, share_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

@router.post("/recycle/{share_name}/move")
async def api_move_to_share_recycle(share_name: str = PathParam(...), body: MoveRequest | None = None):
    # Sanitize path
    if not body or not body.path:
        raise HTTPException(status_code=400, detail="Invalid body")
    sanitized = path_scope.sanitize(body.path)
    if not sanitized:
        raise HTTPException(status_code=400, detail="Invalid path")
    try:
        result = await asyncio.to_thread(share_recycle.move_to_share_recycle, sanitized, share_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return result

@router.post("/recycle/{share_name}/restore")
async def api_restore_from_share_recycle(share_name: str = PathParam(...), body: RestoreRequest | None = None):
    if not body or not body.name:
        raise HTTPException(status_code=400, detail="Invalid body")
    try:
        result = await asyncio.to_thread(share_recycle.restore_from_recycle, share_name, body.name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found")
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return result

@router.delete("/recycle/{share_name}")
async def api_empty_share_recycle(share_name: str = PathParam(...)):
    try:
        count, failed = await asyncio.to_thread(share_recycle.empty, share_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"deleted": count, "failed": failed}

@router.delete("/recycle/{share_name}/item/{name}")
async def api_delete_share_recycle_item(share_name: str = PathParam(...), name: str = PathParam(...)):
    try:
        await asyncio.to_thread(share_recycle.delete_item, share_name, name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"deleted": name}