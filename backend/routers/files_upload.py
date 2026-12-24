"""EthOS NAS — Files Upload Router (HTTP endpoints)

REST:
- POST /api/files/upload?path= — upload one or more files to a directory

Split from routers/files.py (#198, parent #23). Behavior is identical to the
former in-file implementation: quota guard (#156), the 507 free-space guard
(audit S7), streamed 1 MiB chunks and the cancelled-upload ``.part`` orphan
reaping (#17) all stay here. The scope helpers (_sanitize, _permission_denied)
are imported from routers/files.py so the rules stay defined in exactly one
place — same pattern as files_media.py / files_trash.py.
"""

import asyncio
import contextlib
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile

from backend.routers.files import _permission_denied, _sanitize
from backend.services import media_cache, path_scope, quota_service, storage_quota
from backend.services.files_service import (
    InsufficientSpaceError,
    broadcast_mutation,
    ensure_free_space,
    unique_dest,
)

logger = logging.getLogger("ethos-nas.routers.files_upload")

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])

# Derived-media caches live in services/media_cache.py; the upload write loop
# uses its chunk-append helper.
_append_bytes = media_cache.append_bytes


# ── Upload ───────────────────────────────────────────────────────────────────

# Strong references to deferred #17 cleanup tasks: the loop only keeps weak
# refs for bare tasks, and a GC'd task would never reap its .part orphan.
_upload_cleanup_tasks: set[asyncio.Task] = set()


def _spawn_upload_cleanup(append_task, tmp_dest, size, filename, dest) -> None:
    """Wait for a cancelled upload's in-flight append thread, then remove the
    ``.part`` file (#17). Runs as an independent task because the cancellation
    handler sits inside a cancelled scope where any further await would
    re-raise CancelledError before the worker thread finishes — and the thread
    would recreate the orphan right after removal."""

    async def _cleanup() -> None:
        try:
            await append_task
        except BaseException:  # noqa: BLE001 — cleanup must proceed regardless
            pass
        try:
            os.remove(tmp_dest)
        except OSError:
            logger.warning("Upload cleanup could not remove orphan %s", tmp_dest, exc_info=True)
        logger.warning("Upload cancelled after %d bytes: %s → %s", size, filename, dest)

    task = asyncio.get_running_loop().create_task(_cleanup())
    _upload_cleanup_tasks.add(task)
    task.add_done_callback(_upload_cleanup_tasks.discard)


@router.post("/upload")
async def upload_file(
    path: str = Query(...),
    file: UploadFile | None = None,
):
    """Upload a file to the specified directory.

    Args:
        path: Target directory (must be absolute).
        file: The uploaded file(s). If missing or empty → 422/400.
    """
    abs_path = _sanitize(path)
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=400, detail="Target path is not a directory")

    if file is None or file.filename is None or file.filename == "":
        raise HTTPException(
            status_code=422,
            detail="No file provided",
        )

    # Multipart filenames are client-controlled — reduce to a single path
    # component so "../" sequences cannot escape the target directory.
    filename = os.path.basename(file.filename.replace("\\", "/").strip()) or "upload"
    # Never silently replace an existing file, and stream into a temp file so an
    # aborted transfer cannot leave a truncated file under the real name.
    dest = await asyncio.to_thread(unique_dest, abs_path, filename)
    filename = os.path.basename(dest)
    tmp_dest = dest + ".part"

    # Quota (#156): bytes land in the *owner of the target home* — an admin
    # uploading into another account's home consumes that account's quota.
    # Snapshot the usage once; the loop below compares against it so a long
    # transfer cannot creep past the limit between two walks.
    quota_owner = quota_service.owner_of_path(dest) or ""
    quota_limit = quota_service.get_quota(quota_owner)
    quota_used = await asyncio.to_thread(quota_service.usage, quota_owner) if quota_limit else 0
    if quota_limit and quota_used >= quota_limit:
        logger.warning("Upload refused (quota) %s → %s: %d/%d bytes used", filename, dest, quota_used, quota_limit)
        raise HTTPException(
            status_code=413,
            detail=quota_service.exceeded_message(quota_owner, quota_used),
        )

    # Share quota (#451): a target inside a shared folder with an explicit
    # limit is refused up front when the share is already at its limit. The
    # chunked upload path (the main UI engine) enforces the exact size at
    # init/complete; this simple endpoint mirrors the per-user snapshot check.
    share_key = storage_quota.share_of_path(dest)
    if share_key:
        share_limit = storage_quota.get_quota(share_key)
        if share_limit:
            share_used = await asyncio.to_thread(storage_quota.usage, share_key)
            if share_used >= share_limit:
                logger.warning(
                    "Upload refused (share quota) %s → %s: %d/%d bytes used", filename, dest, share_used, share_limit
                )
                raise HTTPException(
                    status_code=409,
                    detail=storage_quota.exceeded_message(share_key, share_used),
                )

    # Stream in 1 MiB chunks — reading the whole upload into memory (await file.read())
    # risks OOM on large NAS files.
    # Audit S7: refuse before writing when the target filesystem is (or would
    # become) full, and re-check every 64 MiB so a long transfer cannot quietly
    # eat the last blocks out from under json_store/SQLite/journald.
    size = 0
    pending_append: asyncio.Future | None = None
    try:
        if os.path.exists(tmp_dest):
            os.remove(tmp_dest)
        await asyncio.to_thread(ensure_free_space, abs_path, 0)
        last_check = 0
        while chunk := await file.read(1024 * 1024):
            if size - last_check >= 64 * 1024 * 1024:
                last_check = size
                await asyncio.to_thread(ensure_free_space, abs_path, 0)
            pending_append = asyncio.ensure_future(asyncio.to_thread(_append_bytes, tmp_dest, chunk))
            # shield: cancelling THIS task must not cancel the append Task —
            # the worker thread cannot be stopped anyway, and the cancellation
            # handler below has to wait for it before removing the .part file,
            # otherwise the thread recreates the orphan right after removal.
            await asyncio.shield(pending_append)
            size += len(chunk)
            if quota_limit and quota_used + size > quota_limit:
                # The transfer crossed the owner's limit mid-stream — drop the
                # partial file and refuse instead of landing an over-quota write.
                with contextlib.suppress(OSError):
                    os.remove(tmp_dest)
                logger.warning(
                    "Upload aborted (quota) %s → %s at %d bytes: limit %d, used %d",
                    filename,
                    dest,
                    size,
                    quota_limit,
                    quota_used,
                )
                raise HTTPException(
                    status_code=413,
                    detail=quota_service.exceeded_message(quota_owner, quota_used, size),
                )
            if share_key and share_limit and share_used + size > share_limit:
                # Share quota (#451): same mid-stream guard for shared folders.
                with contextlib.suppress(OSError):
                    os.remove(tmp_dest)
                logger.warning(
                    "Upload aborted (share quota) %s → %s at %d bytes: limit %d, used %d",
                    filename,
                    dest,
                    size,
                    share_limit,
                    share_used,
                )
                raise HTTPException(
                    status_code=409,
                    detail=storage_quota.exceeded_message(share_key, share_used, size),
                )
        await asyncio.to_thread(os.replace, tmp_dest, dest)
    except InsufficientSpaceError as exc:
        with contextlib.suppress(OSError):
            os.remove(tmp_dest)
        logger.warning("Upload refused (low disk space) %s → %s: %s", filename, dest, exc)
        raise HTTPException(status_code=507, detail=str(exc)) from None
    except PermissionError as exc:
        with contextlib.suppress(OSError):
            os.remove(tmp_dest)
        raise _permission_denied(exc, dest) from exc
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.remove(tmp_dest)
        logger.error("Upload failed %s → %s: %s", filename, dest, exc)
        raise HTTPException(status_code=500, detail=f"Upload failed: {exc}") from exc
    except asyncio.CancelledError:
        # The client vanished mid-upload (or the server is shutting down) and
        # the handler task was cancelled. CancelledError is a BaseException,
        # so none of the handlers above see it — without this the partial file
        # would accumulate next to the destination (#17). Remove it and let
        # the cancellation propagate. An append may still be running in a
        # worker thread (to_thread is not interruptible) and would recreate
        # the .part file right after removal, so when one is in flight the
        # wait+delete is handed to an independent cleanup task — awaiting it
        # inline here would re-raise CancelledError inside the cancelled scope.
        if pending_append is not None and not pending_append.done():
            _spawn_upload_cleanup(pending_append, tmp_dest, size, filename, dest)
        else:
            with contextlib.suppress(OSError):
                os.remove(tmp_dest)
            logger.warning("Upload cancelled after %d bytes: %s → %s", size, filename, dest)
        raise

    logger.info("Uploaded %s → %s (%d bytes)", filename, dest, size)
    # Tell every other Files window about the new file (the chunked
    # endpoints do this too — keep both upload paths consistent).
    broadcast_mutation("upload", abs_path, [{"name": filename, "size": size}])
    return {"ok": True, "path": dest, "size": size, "filename": filename}
