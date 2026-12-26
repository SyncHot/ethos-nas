"""EthOS NAS — Files Search Router (HTTP endpoints)

REST:
- GET /api/files/search?q=&path=          — recursive name search from a directory
- GET /api/files/search-roots             — sensible scopes for universal search
- GET /api/files/universal-search?q=[&roots=&type=&min_size_mb=&max_size_mb=&date_from=&date_to=&offset=&limit=]
  — global multi-root search with type/size/mtime-range filters and pagination

Split from routers/files.py (#200, parent #23). Behavior is identical to the
former in-file implementation: the walk, the extension catalogue and the
default scopes live in services/search_service.py; this router only derives
the caller from the JWT, enforces path scope and delegates.
"""

import asyncio
import datetime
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


def _day_epoch(value: str | None, name: str) -> float | None:
    """Parse a ``YYYY-MM-DD`` filter into the UTC epoch of that day's start."""
    if not value:
        return None
    try:
        day = datetime.date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be YYYY-MM-DD") from None
    return datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc).timestamp()


def _day_epoch_end(value: str | None, name: str) -> float | None:
    """Epoch just past the end of ``value``'s day, so the filter day is inclusive."""
    start = _day_epoch(value, name)
    if start is None:
        return None
    return start + 86400.0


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
    max_size_mb: float = Query(0, ge=0, description="Upper size bound in MB; 0 = no upper bound"),
    date_from: str | None = Query(None, description="Modified-from date YYYY-MM-DD (UTC, inclusive)"),
    date_to: str | None = Query(None, description="Modified-to date YYYY-MM-DD (UTC, inclusive)"),
    offset: int = Query(0, ge=0, description="Skip this many matches per root (pagination)"),
    limit: int = Query(500, ge=1, le=2000),
) -> dict:
    """Search for files across multiple roots in parallel.

    ``q`` is a case-insensitive substring match on the item name. Optional
    filters: ``type`` (file-type category → extension set), ``min_size_mb`` /
    ``max_size_mb`` (size range in MB) and ``date_from`` / ``date_to``
    (mtime range, ``YYYY-MM-DD``, UTC, both inclusive). ``offset`` + ``limit``
    paginate per root: the walk stops early once a page is full, so page N
    never walks the rest of the tree (#507). Invalid roots are reported in
    ``skipped_roots`` rather than failing the whole request.
    """
    term = q.strip().lower()
    if not term:
        return {"query": q, "type": file_type, "roots": [], "skipped_roots": [], "total": 0, "results": []}

    exts = search_service.type_extensions(file_type)
    min_size = int(min_size_mb * 1024 * 1024)
    max_size = int(max_size_mb * 1024 * 1024)
    if max_size and min_size > max_size:
        raise HTTPException(status_code=400, detail="max_size_mb must be >= min_size_mb")
    mtime_from = _day_epoch(date_from, "date_from")
    mtime_to = _day_epoch_end(date_to, "date_to")
    if mtime_from is not None and mtime_to is not None and mtime_from >= mtime_to:
        raise HTTPException(status_code=400, detail="date_from must be on or before date_to")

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
            *[
                asyncio.to_thread(
                    search_service.walk_search, r, term, limit, exts, min_size, max_size, mtime_from, mtime_to, offset
                )
                for r in valid
            ]
        )
        if valid
        else []
    )

    merged, root_stats = search_service.merge_results(zip(valid, outcomes, strict=True))

    return {
        "query": q,
        "type": file_type,
        "min_size_mb": min_size_mb,
        "max_size_mb": max_size_mb,
        "date_from": date_from,
        "date_to": date_to,
        "offset": offset,
        "roots": root_stats,
        "skipped_roots": skipped,
        "truncated_any": any(r["truncated"] for r in root_stats),
        "total": len(merged),
        "results": merged,
    }
