"""EthOS NAS — Files Trash Router (HTTP endpoints)

REST:
- POST   /api/files/trash         — move to trash
- GET    /api/files/trash         — list trash
- POST   /api/files/trash/restore — restore from trash
- DELETE /api/files/trash         — empty trash
- DELETE /api/files/trash/item/{name} — permanently delete one item

Split from routers/files.py (#201, parent #23). Behavior is identical to the
former in-file implementation: storage, ownership and migration live in
services/trash_service.py; this router only derives the caller from the JWT,
enforces path scope and emits events. One account can never list/restore/purge
another account's items; admins can ask for the cross-user view explicitly
(`all=1` / `owner=<username>`).
"""

import asyncio
import logging
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from backend.models import FilePathRequest, TrashRestoreRequest
from backend.routers.files import _permission_denied  # shared 403 explainer (routers→routers is allowed)
from backend.services import path_scope, task_registry, trash_service
from backend.services.files_service import broadcast_mutation
from backend.services.share_recycle import move_to_share_recycle as share_move
from backend.services.thumbnails import _VIDEO_EXTS

logger = logging.getLogger("ethos-nas.routers.files_trash")

# Identity scoping lives in services/path_scope.py so every /api/files surface
# shares the exact same rules (TODO.md P0-06).
_scope_request = path_scope.scope_request

router = APIRouter(dependencies=[Depends(_scope_request)])

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}


def _sanitize(path: str) -> str:
    """Resolve to an absolute path and enforce the per-identity scope."""
    return path_scope.sanitize(path)


def _trash_actor(request: Request) -> tuple[str, bool]:
    return trash_service.actor_from_claims(getattr(request.state, "current_user", None))


def _trash_target_owner(request: Request, owner: str | None) -> tuple[str, bool]:
    username, is_admin = _trash_actor(request)
    try:
        return trash_service.target_owner(username, is_admin, owner)
    except PermissionError as exc:
        logger.warning("Trash: %s tried to access another account's trash", username)
        raise HTTPException(status_code=403, detail=str(exc) or "Admin access required") from exc


def _trash_fallback_home(owner: str, base: str) -> str:
    """Where to restore when the original parent directory is gone."""
    home = f"/home/{owner}"
    if not os.path.isdir(home):
        home = str(Path.home())
    candidate = os.path.join(home, base)
    counter = 0
    while os.path.exists(candidate):
        counter += 1
        candidate = os.path.join(home, f"{base}_{counter}")
    return candidate


@router.post("/trash")
async def move_to_trash(body: FilePathRequest, request: Request) -> dict:
    """Move a file or directory into the caller's trash.

    Runs in a worker thread — cross-device moves (e.g. from /mnt/* onto the
    system disk holding the recycle bin) are full copies and can take minutes
    for large items; doing that on the event loop froze the server.
    """
    abs_path = _sanitize(body.path)
    # lexists: a dangling symlink is still an entry the user can delete.
    if not os.path.lexists(abs_path):
        raise HTTPException(status_code=404, detail="Path not found")
    # Refuse to trash the trash itself or any of its ancestors (moving a
    # directory into its own subtree fails with an opaque OS error).
    trash_abs = str(trash_service.root().resolve())
    if abs_path == trash_abs or trash_abs.startswith(abs_path + os.sep):
        raise HTTPException(status_code=400, detail="Cannot move the trash (or a parent of it) into itself")
    owner, _is_admin = _trash_actor(request)
    # Prefer per-share recycle for paths inside Samba shares
    from backend.services.share_recycle import _find_share_for_path
    share_name = _find_share_for_path(abs_path)
    if share_name:
        try:
            result = await asyncio.to_thread(share_move, abs_path, share_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as e:
            logger.error("Move to share recycle failed for %s: %s", abs_path, e)
            raise HTTPException(status_code=500, detail=f"Move to recycle failed: {e}") from e
    else:
        try:
            result = await asyncio.to_thread(trash_service.move_to_trash, abs_path, owner)
        except PermissionError as exc:
            raise _permission_denied(exc, abs_path) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as e:
            logger.error("Move to trash failed for %s: %s", abs_path, e)
            raise HTTPException(status_code=500, detail=f"Move to trash failed: {e}") from e
    # delete_soft → other windows optimistically remove the item from view.
    broadcast_mutation(
        "delete_soft",
        os.path.dirname(abs_path),
        [{"name": os.path.basename(abs_path)}],
    )
    return {"ok": True, "trashed_as": result["name"], "owner": result.get("owner", owner)}


@router.get("/trash")
async def list_trash(
    request: Request,
    limit: int = Query(0, ge=0, le=5000),
    offset: int = Query(0, ge=0),
    all_users: bool = Query(False, alias="all"),
) -> dict:
    """The caller's trash (admins may pass `all=1` for every namespace)."""
    owner, is_admin = _trash_actor(request)
    if all_users and not is_admin:
        logger.warning("Trash: %s requested the all-users view", owner)
        raise HTTPException(status_code=403, detail="Admin access required")
    try:
        return await asyncio.to_thread(trash_service.list_items, owner, all_users, limit, offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/trash/restore")
async def restore_from_trash(body: TrashRestoreRequest, request: Request, owner: str | None = Query(None)) -> dict:
    """Restore an item owned by the caller (admin may pass `owner=`)."""
    target_owner, _is_admin = _trash_target_owner(request, owner)
    try:
        src, meta_file, meta = await asyncio.to_thread(trash_service.resolve_item, target_owner, body.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Trash item not found") from exc
    dest = meta.get("original_path", "")
    if not dest:
        raise HTTPException(status_code=400, detail="Original path unknown")
    # The stored path is user data written before this request — re-check the
    # caller's scope before writing anything back to disk.
    dest = _sanitize(dest)
    if os.path.exists(dest):
        raise HTTPException(status_code=409, detail="Destination already exists")

    final_dest = dest
    if not os.path.isdir(os.path.dirname(dest)):
        # Original parent directory is gone — restore into the owner's home
        # directory instead of failing with an opaque 500.
        final_dest = _trash_fallback_home(target_owner, os.path.basename(dest))
        logger.warning(
            "Trash restore: original parent %s missing for %s — restoring to %s",
            os.path.dirname(dest),
            body.name,
            final_dest,
        )

    try:
        # Restoring can move gigabytes across filesystems.
        await asyncio.to_thread(shutil.move, str(src), final_dest)
    except OSError as exc:
        logger.error("Trash restore failed %s → %s: %s", src, final_dest, exc)
        raise HTTPException(status_code=500, detail=f"Restore failed: {exc}") from exc
    meta_file.unlink(missing_ok=True)
    broadcast_mutation(
        "restore",
        os.path.dirname(final_dest),
        [{"name": os.path.basename(final_dest)}],
    )
    # A restored photo/video (or an encrypted private item) must reappear in
    # Photos without a manual rescan — the gallery index dropped its row
    # when the item was trashed.  Fire-and-forget; the scan is incremental.
    try:
        lower = final_dest.lower()
        if lower.endswith(".ethos.enc") or os.path.splitext(lower)[1] in (IMAGE_EXTS | _VIDEO_EXTS):
            from backend.routers.gallery import _run_rescan

            task_registry.spawn(_run_rescan(), name="gallery-rescan")
    except Exception as exc:
        logger.warning("Trash restore: gallery rescan trigger failed: %s", exc)
    return {"ok": True, "restored_to": final_dest, "fallback_home": final_dest != dest, "owner": target_owner}


@router.delete("/trash")
async def empty_trash(request: Request, all_users: bool = Query(False, alias="all")) -> dict:
    """Permanently delete the caller's trash items (admins: `all=1`)."""
    owner, is_admin = _trash_actor(request)
    if all_users and not is_admin:
        logger.warning("Trash: %s tried to empty every account's trash", owner)
        raise HTTPException(status_code=403, detail="Admin access required")
    count, failed = await asyncio.to_thread(trash_service.empty, owner, all_users)
    if failed:
        logger.error("Empty trash: %d item(s) could not be removed (%s)", failed, "all users" if all_users else owner)
    from backend.services.notifications_service import emit_event

    emit_event(
        "info", "Trash emptied", f"{owner}: {count} item(s){' (all users)' if all_users else ''}", source="files"
    )
    return {"ok": True, "deleted_count": count, "failed_count": failed, "scope": "all" if all_users else owner}


@router.delete("/trash/item/{name}")
async def delete_trash_item(name: str, request: Request, owner: str | None = Query(None)) -> dict:
    """Permanently delete one item owned by the caller (admin may pass `owner=`)."""
    target_owner, _is_admin = _trash_target_owner(request, owner)
    try:
        deleted = await asyncio.to_thread(trash_service.delete_item, target_owner, name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Trash item not found") from exc
    except OSError as exc:
        logger.error("Trash permanent delete failed for %s: %s", name, exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True, "deleted": deleted, "owner": target_owner}
