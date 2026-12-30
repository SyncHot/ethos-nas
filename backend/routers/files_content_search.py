"""EthOS NAS — Files Content Search Router

REST:
- GET /api/files/content-search?q=&roots=...
  Full-text search over indexed content with snippets.
"""

import asyncio
import logging
import os
from fastapi import APIRouter, Depends, HTTPException, Query

from backend.services import path_scope, content_index_service, task_registry

logger = logging.getLogger("ethos-nas.routers.files_content_search")
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


@router.get("/content-search")
async def content_search(
    q: str = Query(..., min_length=1),
    roots: str | None = Query(None, description="CSV of root paths; default = auto scopes"),
    limit: int = Query(500, ge=1, le=2000),
):
    term = q.strip()
    if not term:
        return {"query": q, "results": [], "total": 0}
    # Determine roots
    if roots:
        raw_roots = [r.strip() for r in roots.split(",") if r.strip()]
    else:
        # use default search roots from search_service
        from backend.services import search_service

        raw_roots = [r["path"] for r in search_service.default_search_roots()]
    # Sanitize
    safe_roots = []
    for r in raw_roots:
        try:
            s = path_scope.sanitize(r)
            if os.path.isdir(s):
                safe_roots.append(s)
        except HTTPException:
            continue
    if not safe_roots:
        raise HTTPException(status_code=400, detail="No valid roots")
    # Optionally trigger incremental reindex in background
    # For simplicity, run quick reindex in thread
    try:
        # reindex changed files (non-blocking)
        task_registry.spawn(asyncio.to_thread(content_index_service.reindex_changed, safe_roots))
    except Exception:
        logger.error("Failed to spawn reindex task", exc_info=True)
    results = await asyncio.to_thread(content_index_service.search_content, term, safe_roots, limit)
    return {"query": q, "roots": safe_roots, "total": len(results), "results": results}
