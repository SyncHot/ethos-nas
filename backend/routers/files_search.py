"""EthOS NAS — Files Search Router (HTTP endpoints)

REST:
- GET /api/files/search?q=&path=          — recursive name search from a directory
- GET /api/files/search-roots             — sensible scopes for universal search
- GET /api/files/universal-search?q=[&roots=&type=&min_size_mb=] — global multi-root search

Split from routers/files.py (#200, parent #23). Behavior is identical to the
former in-file implementation: the walk, the extension catalogue and the
default scopes live in services/search_service.py; this router only derives
the caller from the JWT, enforces path scope and delegates.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.services import path_scope, search_service

logger = logging.getLogger("ethos-nas.routers.files_search")

# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06).
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


def _sanitize(path: str) -> str:
    """Resolve to an absolute path and enforce the per-identity scope."""
    return path_scope.sanitize(path)


@router.get("/search")
async def search_files(
    q: str = Query(...),
    path: str = Query("/"),
    limit: int = Query(500, ge=1, le=2000),
):
    """Recursively search for items whose names contain q (case-insensitive)."""
    if path == "/":
        # The API default is the filesystem root, which only admins may use.
        # Non-admins search their own home instead of getting a bare 403.
        username, role = path_scope.current_identity()
        if role != "admin":
            path = path_scope.home_dir(username) or path
    root_path = _sanitize(path)
    if not os.path.isdir(root_path):
        raise HTTPException(status_code=400, detail="Search path is not a directory")
    term = q.strip().lower()
    if not term:
        return {"query": q, "root": root_path, "results": [], "truncated": False}
    results, truncated = await asyncio.to_thread(search_service.walk_search, root_path, term, limit)
    return {"query": q, "root": root_path, "results": results, "truncated": truncated}


@router.get("/search-roots")
async def get_search_roots() -> dict:
    """Sensible search scopes for the caller (admin also gets `/`)."""
    roots = search_service.default_search_roots()
    _username, role = path_scope.current_identity()
    if role == "admin" and "/" in search_service.real_mountpoints():
        roots.append({"path": "/", "label": "Entire filesystem (/)"})
    return {"roots": roots}


@router.get("/universal-search")
async def universal_search(
    q: str = Query(..., min_length=1),
    roots: str | None = Query(None, description="CSV of root paths; default = auto scopes"),
    file_type: str = Query("all", alias="type", pattern="^(all|images|video|audio|docs|archives|code)$"),
    min_size_mb: float = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=2000),
) -> dict:
    """Search for files across multiple roots in parallel.

    ``q`` is a case-insensitive substring match on the item name. Optional
    filters: ``type`` (file-type category → extension set), ``min_size_mb``,
    and per-root result ``limit``. Invalid roots are reported in
    ``skipped_roots`` rather than failing the whole request.
    """
    term = q.strip().lower()
    if not term:
        return {"query": q, "type": file_type, "roots": [], "skipped_roots": [], "total": 0, "results": []}

    exts = search_service.type_extensions(file_type)
    min_size = int(min_size_mb * 1024 * 1024)

    if roots:
        raw_roots = [r.strip() for r in roots.split(",") if r.strip()]
    else:
        raw_roots = [r["path"] for r in search_service.default_search_roots()]

    valid: list[str] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for raw in raw_roots:
        try:
            p = _sanitize(raw)
        except HTTPException:
            skipped.append({"root": raw, "reason": "invalid path"})
            continue
        if p in seen:
            continue
        seen.add(p)
        if os.path.isdir(p):
            valid.append(p)
        else:
            skipped.append({"root": raw, "reason": "not a directory"})

    outcomes = (
        await asyncio.gather(
            *[asyncio.to_thread(search_service.walk_search, r, term, limit, exts, min_size) for r in valid]
        )
        if valid
        else []
    )

    merged, root_stats = search_service.merge_results(zip(valid, outcomes, strict=True))

    return {
        "query": q,
        "type": file_type,
        "min_size_mb": min_size_mb,
        "roots": root_stats,
        "skipped_roots": skipped,
        "truncated_any": any(r["truncated"] for r in root_stats),
        "total": len(merged),
        "results": merged,
    }
