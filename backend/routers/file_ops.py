"""EthOS NAS — File Operations Router (HTTP endpoints)
# pi-lens: ignore-missing-imports
# pi-lens: ignore-all

REST:
- POST   /api/files/copy     — start a background copy (returns op_id)
- POST   /api/files/move     — start a background move (returns op_id)
- GET    /api/files/ops/{op_id} — progress snapshot of a file operation
- POST   /api/files/ops/{op_id}/cancel — cooperative cancel of a running batch op (#460)
- DELETE /api/files/delete    — start a background hard delete (returns op_id)
- GET    /api/files/zip       — create and download zip archive of selected items
- POST   /api/files/chunked/init        — initialize chunked upload session
- POST   /api/files/chunked/upload      — append a chunk to an in-progress upload
- GET    /api/files/chunked/status      — resume probe: chunks already received (#509)
- POST   /api/files/chunked/complete    — finalize chunked upload

EventBroadcaster: Every successful mutation broadcasts to connected WebSocket clients.
"""

import asyncio
import json as _json
import logging
import os
import shutil
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, Form, File, Request  # pyright: ignore[reportMissingImports]
from pydantic import BaseModel, Field  # pyright: ignore[reportMissingImports]
from fastapi.responses import FileResponse  # pyright: ignore[reportMissingImports]
from starlette.background import BackgroundTask  # pyright: ignore[reportMissingImports]

from backend.services import file_undo, path_scope, quota_service, storage_quota, trash_service
from backend.services.files_service import (
    InsufficientSpaceError,
    broadcast_mutation,
    start_copy_operation,
    start_move_operation,
    get_file_op,
    start_hard_delete_operation,
    create_zip_archive,
    get_events_for_dir,
    clear_events,
    create_chunked_upload,
    chunked_upload_status,
    append_chunk,
    complete_chunked_upload,
    start_trash_operation,
    start_purge_operation,
    cancel_file_op,
)

logger = logging.getLogger("ethos-nas.routers.file_ops")
# Same per-role path scope as the File Manager — without this dependency a
# non-admin could copy/move/delete anywhere the service user can reach.
router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


class CopyMoveRequest(BaseModel):
    """Body for POST /copy and /move."""

    model_config = {"extra": "forbid"}

    sources: list[str] = Field(min_length=1)
    dest_dir: str = Field(min_length=1)


class HardDeleteRequest(BaseModel):
    """Body for DELETE /delete."""

    model_config = {"extra": "forbid"}

    paths: list[str] = Field(min_length=1)


class TrashBatchRequest(BaseModel):
    """Body for POST /trash/batch (move many items to the caller's trash)."""

    model_config = {"extra": "forbid"}

    paths: list[str] = Field(min_length=1)


class TrashPurgeItem(BaseModel):
    """One trash entry to delete permanently."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    owner: str | None = None


class TrashPurgeRequest(BaseModel):
    """Body for DELETE /trash/items."""

    model_config = {"extra": "forbid"}

    items: list[TrashPurgeItem] = Field(min_length=1)


def _sanitize_many(paths: object) -> list[str]:
    """Scope-check every path in a request list (non-list input passes through)."""
    if not isinstance(paths, list):
        return []
    return [path_scope.sanitize(str(p)) for p in paths]


@router.post("/copy")
async def api_copy(body: CopyMoveRequest):
    """Start a background copy of files/directories.

    Body: {sources: [path1, path2, ...], dest_dir: "/absolute/path/to/dest"}
    Returns immediately with {op_id} — poll GET /api/files/ops/{op_id} for
    live progress (the blocking copy runs in a worker thread).
    """
    sources = _sanitize_many(body.sources)
    dest_dir = path_scope.sanitize(body.dest_dir)

    try:
        op_id = await start_copy_operation(sources, dest_dir)
    except quota_service.QuotaExceededError as exc:
        raise HTTPException(status_code=413, detail=exc.detail) from None
    except storage_quota.ShareQuotaExceededError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id}


@router.get("/ops/{op_id}")
async def api_get_op(op_id: str):
    """Progress snapshot of a copy/move operation.

    Returns {op_id, action, status(running|done), total, index, current,
             percent, bytes_done, bytes_total, succeeded, failed} or 404.
    """
    op = get_file_op(op_id)
    if not op:
        raise HTTPException(status_code=404, detail="Unknown operation")
    return op


@router.post("/ops/{op_id}/cancel")
async def api_cancel_op(op_id: str):
    """Cooperatively cancel a running copy/move/trash/delete/purge batch (#460).

    The worker stops after the current item — completed items stay landed
    (moves keep their undo entries, no half-copied files) and the op settles
    as ``cancelled`` with the partial result. Returns the current snapshot
    immediately; poll GET /api/files/ops/{op_id} for the final state. Cancelling
    an already-finished op is a no-op that returns its snapshot; 404 = unknown.
    """
    snap = cancel_file_op(op_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Unknown operation")
    return snap


@router.post("/move")
async def api_move(body: CopyMoveRequest, request: Request):
    """Start a background move/cut of files/directories.

    Body: {sources: [path1, path2, ...], dest_dir: "/absolute/path/to/dest"}
    Returns immediately with {op_id} — poll GET /api/files/ops/{op_id} for
    live progress (the blocking move runs in a worker thread).

    The acting account is recorded on the op so a completed move can be
    undone through POST /undo (#45) — moves are not covered by the Trash.
    """
    sources = _sanitize_many(body.sources)
    dest_dir = path_scope.sanitize(body.dest_dir)
    username, _is_admin = trash_service.actor_from_claims(getattr(request.state, "current_user", None))

    try:
        op_id = await start_move_operation(sources, dest_dir, username=username)
    except quota_service.QuotaExceededError as exc:
        raise HTTPException(status_code=413, detail=exc.detail) from None
    except storage_quota.ShareQuotaExceededError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id}


@router.post("/undo")
async def api_undo(request: Request):
    """Reverse the caller's newest move/rename (#45).

    Pops the newest undo entry, validates every item (destination still
    exists, original location free) and moves everything back — cross-device
    falls back to copy+delete. A stale entry (an item was moved or renamed
    again since) is discarded with 409 so the next-older entry stays
    undoable; the stack is per user and capped (services/file_undo.py).
    """
    username, _is_admin = trash_service.actor_from_claims(getattr(request.state, "current_user", None))
    entry = file_undo.pop_undo(username)
    if not entry:
        raise HTTPException(status_code=404, detail="Nothing to undo")
    items = entry.get("items") or []

    # Validate everything before moving anything — a half-applied undo is
    # worse than none. sanitize() raises HTTPException on scope denial.
    checked: list[tuple[str, str]] = []
    for it in items:
        dst = path_scope.sanitize(str(it.get("dst", "")))
        src = path_scope.sanitize(str(it.get("src", "")))
        if not os.path.lexists(dst):
            logger.warning("Undo discarded for %s: %s no longer exists", username, dst)
            raise HTTPException(
                status_code=409,
                detail=f"Cannot undo: '{os.path.basename(dst.rstrip('/'))}' is no longer at its destination (moved or renamed again?)",
            )
        if os.path.lexists(src):
            logger.warning("Undo discarded for %s: %s exists again", username, src)
            raise HTTPException(
                status_code=409,
                detail=f"Cannot undo: '{os.path.basename(src.rstrip('/'))}' already exists at the original location",
            )
        checked.append((src, dst))

    undone = 0
    errors: list[str] = []
    for src, dst in checked:
        try:
            try:
                os.rename(dst, src)
            except OSError:
                shutil.move(dst, src)  # cross-device / permission fallback
            undone += 1
        except (PermissionError, OSError) as exc:
            errors.append(f"{os.path.basename(dst)}: {exc}")
            logger.error("Undo failed %s → %s: %s", dst, src, exc, exc_info=True)

    # Refresh every affected parent directory in open windows (same event the
    # move itself broadcasts; request-scoped identity keeps it per-user).
    for parent in sorted({os.path.dirname(s) for s, _ in checked}):
        broadcast_mutation("move", parent, None)

    if undone == 0:
        # Surface the underlying reason: on locked-down homes (sticky dir +
        # foreign file ownership) rename can be EPERM even when the ACLs allow
        # the write — a generic message would hide that from UI and logs.
        detail = "Undo failed — no item could be restored"
        if errors:
            detail += ": " + "; ".join(errors[:3])
        raise HTTPException(status_code=500, detail=detail)
    return {"ok": True, "undone": undone, "failed": len(errors), "kind": entry.get("kind")}


@router.delete("/delete")
async def api_hard_delete(body: HardDeleteRequest):
    """Permanently delete files/directories from disk (background op).

    Body: {paths: [path1, path2, ...]}
    Returns immediately with {op_id} — poll GET /api/files/ops/{op_id} for
    progress. The blocking deletion runs in a worker thread so large deletes
    never stall the event loop.
    """
    paths = _sanitize_many(body.paths)

    try:
        op_id = await start_hard_delete_operation(paths)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id}


@router.post("/trash/batch")
async def api_trash_batch(body: TrashBatchRequest, request: Request):
    """Move several files/directories into the caller's trash (background op).

    Body: {paths: [path1, path2, ...]}
    Returns immediately with {op_id} — poll GET /api/files/ops/{op_id}.
    Cross-device moves copy with byte progress; failures carry a reason.
    """
    paths = _sanitize_many(body.paths)
    username, _is_admin = trash_service.actor_from_claims(getattr(request.state, "current_user", None))
    try:
        op_id = await start_trash_operation(paths, username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id}


@router.delete("/trash/items")
async def api_trash_purge(body: TrashPurgeRequest, request: Request):
    """Permanently delete selected trash entries (background op).

    Body: {items: [{name, owner?}, ...]} — a non-admin may only name their own
    namespace; admins may pass `owner` for the all-users view.
    """
    username, is_admin = trash_service.actor_from_claims(getattr(request.state, "current_user", None))
    resolved: list[dict] = []
    for item in body.items:
        try:
            owner, _ = trash_service.target_owner(username, is_admin, item.owner)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            trash_service.valid_item_name(item.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        resolved.append({"name": item.name, "owner": owner})
    try:
        op_id = await start_purge_operation(resolved)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id}


@router.delete("/trash/all")
async def api_trash_empty(request: Request, all_users: bool = Query(False, alias="all")):
    """Permanently delete every trash item (background op).

    Admins may pass `?all=1` to purge every account's namespace. Returns
    {op_id, total}; `op_id` is null when the trash was already empty.
    """
    username, is_admin = trash_service.actor_from_claims(getattr(request.state, "current_user", None))
    if all_users and not is_admin:
        logger.warning("Trash: %s tried to empty every account's trash", username)
        raise HTTPException(status_code=403, detail="Admin access required")
    listing = await asyncio.to_thread(trash_service.list_items, username, all_users, 0, 0)
    items = [{"name": it["name"], "owner": it.get("owner") or username} for it in listing.get("items", [])]
    if not items:
        return {"op_id": None, "total": 0}
    try:
        op_id = await start_purge_operation(items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"op_id": op_id, "total": len(items)}


def _cleanup_zip(path: str) -> None:
    """Remove a served zip archive (runs after the response completes)."""
    try:
        os.remove(path)
    except OSError:
        pass  # best-effort cleanup — nothing to report


@router.get("/zip")
async def api_zip(path: str = Query(...)):
    """Create a zip archive from selected items.

    Path format: comma-separated or JSON-encoded list of absolute paths.
    Returns streaming ZIP download with Content-Disposition: attachment.
    The temporary archive is deleted as soon as the response finishes —
    previously it accumulated in backend/data/temp forever.
    """
    try:
        # Parse path parameter — could be a single path, comma-separated list,
        # or JSON array. (Paths containing commas must use the JSON form.)
        if isinstance(path, str) and path.startswith("["):
            sources = _json.loads(path)
        else:
            sources = [p.strip() for p in path.split(",") if p.strip()]

        if not sources or not isinstance(sources, list):
            raise HTTPException(status_code=400, detail="No items selected for zip")

        sources = _sanitize_many(sources)

        result = await create_zip_archive(sources)
        return FileResponse(
            result["path"],
            media_type="application/zip",
            filename=result["filename"],
            headers={"Content-Disposition": f'attachment; filename="{result["filename"]}"'},
            background=BackgroundTask(_cleanup_zip, result["path"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/chunked/init")
async def api_chunk_init(body: dict):
    """Initialize a chunked upload session.

    Body: {file_id: "unique-id", filename: "name.ext" | "rel/path/name.ext",
           dest_dir: "...", total_size: N}
    Returns: {upload_id, dest_dir, filename}

    The filename may be a relative path (folder upload, #510 —
    ``webkitRelativePath``); files_service._safe_relpath() normalizes it and
    rejects traversal before anything touches the filesystem.
    """
    file_id = body.get("file_id") or str(uuid.uuid4())
    filename = body.get("filename") or "uploaded"
    dest_dir = path_scope.sanitize(body.get("dest_dir") or "/tmp")
    # Exact byte count — lets complete() reject a truncated transfer instead of
    # moving it over the destination and reporting success.
    try:
        total_size = int(body.get("total_size") or 0)
    except (TypeError, ValueError):
        total_size = 0

    if total_size <= 0:
        raise HTTPException(status_code=400, detail="total_size must be > 0 for chunked uploads")

    try:
        return await asyncio.to_thread(create_chunked_upload, file_id, dest_dir, filename, total_size)
    except quota_service.QuotaExceededError as exc:
        raise HTTPException(status_code=413, detail=exc.detail) from None
    except storage_quota.ShareQuotaExceededError as exc:
        # Share quota (#451): the destination shared folder is at its limit.
        raise HTTPException(status_code=409, detail=exc.detail) from None
    except InsufficientSpaceError as exc:
        # Audit S7: the target (or the chunk-staging) filesystem is full.
        raise HTTPException(status_code=507, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/chunked/upload")
async def api_chunk_upload(upload_id: str = Form(...), chunk_index: int = Form(...), data: bytes = File(...)):
    """Append a chunk to an in-progress upload.

    Parameters via multipart/form-data:
      - upload_id: The session ID from /chunked/init
      - chunk_index: Zero-based index of this chunk
      - data: Raw binary chunk data (handled by FastAPI form parser)

    Returns progress status including percentage complete.
    """
    try:
        return await asyncio.to_thread(append_chunk, upload_id, chunk_index, data)
    except InsufficientSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from None
    except quota_service.QuotaExceededError as exc:
        raise HTTPException(status_code=413, detail=exc.detail) from None
    except storage_quota.ShareQuotaExceededError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/chunked/status")
async def api_chunk_status(upload_id: str):
    """Resume probe for a chunked upload session (#509).

    Query parameter:
      - upload_id: The session ID from /chunked/init

    Returns {upload_id, resumable, chunks_received, next_index, received_bytes,
    total_size} so the client can resume from the first missing chunk instead
    of restarting the whole file. 404 when the server no longer knows the
    session (expired/restarted) — the client then falls back to a fresh init.
    """
    try:
        return await asyncio.to_thread(chunked_upload_status, upload_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.post("/chunked/complete")
async def api_chunk_complete(upload_id: str = Form(...)):
    """Finalize a chunked upload — move temp file to destination.

    Returns the final upload result with path and size.
    """
    try:
        return await asyncio.to_thread(complete_chunked_upload, upload_id)
    except quota_service.QuotaExceededError as exc:
        raise HTTPException(status_code=413, detail=exc.detail) from None
    except storage_quota.ShareQuotaExceededError as exc:
        # Share quota (#451): the staged bytes would overflow the share limit.
        raise HTTPException(status_code=409, detail=exc.detail) from None
    except InsufficientSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/events")
async def api_get_events(dir_path: str = Query("/")):
    """Get recent file mutation events for a directory.

    Used by the reactive sync system to detect changes that need refetching.
    Returns list of {action, path, items, timestamp}.
    """
    try:
        return {"events": get_events_for_dir(dir_path)}
    except Exception as exc:
        logger.error("Failed to get events for %s: %s", dir_path, exc)
        return {"events": []}


@router.delete("/events")
async def api_clear_events():
    """Clear all stored mutation events."""
    clear_events()
    return {"ok": True}
