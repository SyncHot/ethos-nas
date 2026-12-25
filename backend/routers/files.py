"""EthOS NAS — File Manager Router

REST:
- GET    /api/files?path=...      — list directory
- POST   /api/files/mkdir         — create directory
- POST   /api/files/touch         — create empty file
- DELETE /api/files               — delete file/directory
- PUT    /api/files/rename        — rename
- GET    /api/files/download?path — download file
- GET    /api/files/raw?path      — serve raw content (Range-capable)
(upload endpoint lives in routers/files_upload.py — #198)
(search endpoints live in routers/files_search.py — #200)
- POST   /api/files/trash         — move to trash (router: files_trash.py — #201)
- GET    /api/files/trash         — list trash (router: files_trash.py — #201)
- POST   /api/files/trash/restore — restore from trash (router: files_trash.py — #201)
- DELETE /api/files/trash         — empty trash (router: files_trash.py — #201)
(thumbnail/media endpoints live in routers/files_media.py — #199)
(extract endpoint lives in routers/files_extract.py — #204)
(transcode endpoints live in routers/files_transcode.py — #202)
"""

# ── Module map — grep a section name, then read only that slice ─────────────
# Routes               list, mkdir/touch, delete/rename, download/raw, write
# (Upload lives in routers/files_upload.py — #198)
# (Favorites live in routers/files_favorites.py — #203)
# (Trash lives in routers/files_trash.py — #201)
# (Search lives in routers/files_search.py — #200)
# (Media/thumbs live in routers/files_media.py — #199)
# (Extract lives in routers/files_extract.py — #204)

import asyncio
import contextlib
import ctypes
import errno
import logging
import os
import platform
import shutil
import threading
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse

from backend.models import (
    FileContentRequest,
    FilePathRequest,
    FileRenameRequest,
    MkdirRequest,
)
from backend.services import file_undo
from backend.services import path_scope

from backend.services import trash_service
from backend.services.files_service import (
    _dir_size_capped,
    _file_info,
    broadcast_mutation,
)

try:
    import grp
except ImportError:  # grp is Linux-only
    grp = None  # type: ignore[assignment]
try:
    import pwd
except ImportError:  # pwd is Linux-only
    pwd = None  # type: ignore[assignment]

logger = logging.getLogger("ethos-nas.routers.files")
# Identity scoping lives in services/path_scope.py so sync.py and file_ops.py
# share the exact same rules (TODO.md P0-06).
_scope_request = path_scope.scope_request


router = APIRouter(dependencies=[Depends(_scope_request)])

# Recycle bin storage lives in services/trash_service.py (per-user namespaces).
# Derived-media caches (thumbnails, covers) live in services/media_cache.py —
# the media endpoints use them via routers/files_media.py (#199); the upload
# endpoint uses them via routers/files_upload.py (#198).


def _sanitize(path: str) -> str:
    """Resolve to an absolute path and enforce the per-identity scope.

    Delegates to services/path_scope.py so sync.py and file_ops.py apply the
    identical rule: non-admins are limited to their own home, /mnt and /media.
    Write endpoints must keep using this function.
    """
    return path_scope.sanitize(path)


def _sanitize_read(path: str) -> str:
    """Scope check for read-only endpoints, including received shares."""
    return path_scope.sanitize_read(path)


def _current_username(request: Request) -> str:
    payload = getattr(request.state, "current_user", None) or {}
    return payload.get("username") or "default"


def _permission_denied(exc: Exception, path: str) -> HTTPException:
    """Build a 403 that explains the service-user permission model.

    The server runs as a dedicated service user (see docs/service-user.md),
    not as the logged-in PAM user — so a PermissionError means the *service*
    user lacks access to this path, not the human. Spell out owner/mode and
    the fix instead of a bare errno.
    """
    owner = group = "?"
    mode = "?"
    me = "the server user"
    probe = path if os.path.exists(path) else os.path.dirname(path)
    try:
        st = os.stat(probe)
        if pwd is not None:
            owner = pwd.getpwuid(st.st_uid).pw_name
            me = pwd.getpwuid(os.getuid()).pw_name
        if grp is not None:
            group = grp.getgrgid(st.st_gid).gr_name
        mode = format(st.st_mode & 0o7777, "o").rjust(4, "0")
    except (OSError, KeyError):
        pass  # probe failure means 'not present'
    logger.error("Permission denied on %s: running as %s, %s is %s:%s mode %s", path, me, probe, owner, group, mode)
    if pwd is None:
        hint = (
            "Fix: re-run `sudo bash setup_scripts/setup_service.sh` (grants the service user an ACL on the admin home)."
        )
    else:
        hint = (
            f"Fix: re-run `sudo bash setup_scripts/setup_service.sh` (grants the service user "
            f"an ACL on the admin home), or grant this path directly: "
            f"`sudo setfacl -R -m u:{me}:rwx -dm u:{me}:rwx '{probe}'`."
        )
    return HTTPException(
        status_code=403,
        detail=(
            f"Permission denied — the server runs as '{me}', not your login user, "
            f"and cannot access {path} ({probe} is owned by {owner}:{group}, mode {mode}). " + hint
        ),
    )


# Video thumbnail engine (master frame, per-size slots, covers, face crop)
# lives in services/thumbnails.py; transcodes moved to routers/files_transcode.py (#202).


# ── Atomic no-replace rename (#461) ──────────────────────────────────────────
# ``os.rename`` silently overwrites an existing target (POSIX), so a plain
# lexists-check + os.rename is a TOCTOU race: two concurrent renames to the
# same name can both pass the check and one file is lost (#461). The kernel
# side fix is renameat2(2) with RENAME_NOREPLACE, which makes the no-overwrite
# guarantee atomic. Filesystems/kernels without support fall back to a
# per-target in-process lock + re-check; ethos-nas runs as a single systemd
# service, so within this process the lock serialises every rename of the
# same target (documented limitation: it does not cover multiple server
# processes, which this deployment never has).

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1  # <linux/fs.h>
# Raw-syscall numbers for kernels/glibc without an exported renameat2 symbol.
_RENAMEAT2_NR = {"x86_64": 316, "aarch64": 276}.get(platform.machine())


def _load_renameat2():
    """Return a renameat2(AT_FDCWD, src, AT_FDCWD, dst, flags) callable or None."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:  # pragma: no cover — non-Linux or crippled libc
        return None
    fn = getattr(libc, "renameat2", None)  # glibc >= 2.28
    if fn is not None:
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        return fn
    if _RENAMEAT2_NR is not None:
        raw = libc.syscall
        raw.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        raw.restype = ctypes.c_long
        nr = _RENAMEAT2_NR
        return lambda *args: raw(nr, *args)
    return None


_RENAMEAT2 = _load_renameat2()

# Per-target fallback locks (dst path → [lock, refcount]); entries are removed
# once the last holder leaves so the map cannot grow without bound.
_rename_locks_guard = threading.Lock()
_rename_locks: dict[str, list] = {}


def _target_lock(dst: str) -> threading.Lock:
    key = os.path.abspath(dst)
    with _rename_locks_guard:
        entry = _rename_locks.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _rename_locks[key] = entry
        entry[1] += 1
        return entry[0]


def _release_target_lock(dst: str) -> None:
    key = os.path.abspath(dst)
    with _rename_locks_guard:
        entry = _rename_locks.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            _rename_locks.pop(key, None)


def _locked_rename(src: str, dst: str) -> None:
    """Fallback rename for filesystems without renameat2(RENAME_NOREPLACE).

    Serialises renames of the same target within this process (ethos-nas is a
    single systemd service), re-checks the target under the lock and then
    renames. Raises FileExistsError on collision, like the primary path.
    """
    lock = _target_lock(dst)
    try:
        with lock:
            if os.path.lexists(dst):
                raise FileExistsError(errno.EEXIST, "Target exists", dst)
            os.rename(src, dst)
    finally:
        _release_target_lock(dst)


def rename_no_replace(src: str, dst: str) -> None:
    """Rename ``src`` to ``dst`` atomically, refusing to overwrite ``dst``.

    Primary path: renameat2(2) with RENAME_NOREPLACE — the kernel guarantees
    no-overwrite even under concurrent renames. Raises FileExistsError when
    ``dst`` exists; other failures propagate as OSError.
    """
    if _RENAMEAT2 is not None:
        rc = _RENAMEAT2(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), dst)
        if err not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise OSError(err, os.strerror(err), src)
        # Kernel knows the syscall but this filesystem lacks NOREPLACE support.
        logger.debug("renameat2 NOREPLACE unsupported (%s); lock fallback for %s", os.strerror(err), dst)
    _locked_rename(src, dst)


# ── Routes ────────────────────────────────────────────────────────────────────


@router.get("")
async def list_directory(
    path: str = Query("/"),
    limit: int = Query(0, ge=0, le=100_000),
    offset: int = Query(0, ge=0),
) -> dict:
    """List contents of a directory.

    Args:
        path: Absolute filesystem path to the directory
    """
    abs_path = _sanitize_read(path)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Path not found")
    if not os.path.isdir(abs_path):
        raise HTTPException(status_code=400, detail="Path is not a directory")

    def _list() -> tuple[int, list[dict]]:
        # Two-phase so a paged request never stats the whole directory:
        #   1. `scandir` gives name + type from the directory entry itself
        #      (d_type on ext4/xfs — no syscall), sorted dirs-first/name.
        #   2. only the requested slice is stat()'d and formatted.
        # uid/gid → name lookups are cached (`_user_name`/`_group_name`).
        entries: list[tuple[str, str, bool]] = []
        with os.scandir(abs_path) as it:
            for entry in it:
                # The per-volume recycle bin is managed through Trash, never
                # browsed/deleted through the file list (deleting an item there
                # would "trash" it a second time).
                if entry.name == trash_service.VOLUME_TRASH_NAME:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    is_dir = False
                entries.append((entry.name, entry.path, is_dir))
        entries.sort(key=lambda e: (0 if e[2] else 1, e[0].lower()))
        window = entries[offset : offset + limit] if limit else entries[offset:]
        page = [info for info in (_file_info(path) for _name, path, _dir in window) if info]
        return len(entries), page

    try:
        total, files = await asyncio.to_thread(_list)
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc

    return {
        "path": abs_path,
        "files": files,
        "total": total,
        "limit": limit,
        "offset": offset,
        # Own scope only: a received share is always read-only.
        "can_write": path_scope.can_write(abs_path),
    }


@router.get("/stat")
async def stat_item(path: str = Query("/"), dir_size: bool = Query(False)) -> dict:
    """Return metadata for a single file or directory (for the Properties dialog).

    ``dir_size=1`` additionally computes the recursive byte size of a directory
    (#45) — capped at ``_DIR_SIZE_MAX_ENTRIES`` entries; ``dir_size_partial``
    says when the cap (or an unreadable entry) made the number incomplete.
    """
    abs_path = _sanitize_read(path)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Path not found")
    info = _file_info(abs_path)
    if not info:
        raise HTTPException(status_code=403, detail="Permission denied")
    if info["is_dir"]:
        try:
            info["item_count"] = await asyncio.to_thread(lambda: len(os.listdir(abs_path)))
        except OSError:
            info["item_count"] = None
        info["size"] = 0
        if dir_size:
            total, partial = await asyncio.to_thread(_dir_size_capped, abs_path)
            info["dir_size_bytes"] = total
            info["dir_size_partial"] = partial
    info["can_write"] = path_scope.can_write(abs_path)
    return info


@router.post("/mkdir")
async def make_directory(body: MkdirRequest) -> dict:
    """Create a new directory."""
    abs_path = _sanitize(body.path)
    if os.path.exists(abs_path):
        raise HTTPException(status_code=409, detail="Path already exists")
    try:
        os.makedirs(abs_path)
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc
    except OSError as exc:
        logger.error("mkdir failed for %s: %s", abs_path, exc)
        raise HTTPException(status_code=500, detail=f"Cannot create folder: {exc}") from exc
    broadcast_mutation(
        "mkdir",
        os.path.dirname(abs_path),
        [{"name": os.path.basename(abs_path)}],
    )
    return {"ok": True, "path": abs_path}


@router.post("/touch")
async def create_file(body: FilePathRequest) -> dict:
    """Create an empty file."""
    abs_path = _sanitize(body.path)
    if os.path.exists(abs_path):
        raise HTTPException(status_code=409, detail="File already exists")
    try:
        Path(abs_path).touch()
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc
    except OSError as exc:
        logger.error("touch failed for %s: %s", abs_path, exc)
        raise HTTPException(status_code=500, detail=f"Cannot create file: {exc}") from exc
    broadcast_mutation(
        "touch",
        os.path.dirname(abs_path),
        [{"name": os.path.basename(abs_path)}],
    )
    return {"ok": True, "path": abs_path}


@router.delete("")
async def delete_item(body: FilePathRequest) -> dict:
    """Delete a file or directory (recursive). Runs in a worker thread so
    large recursive deletes never block the event loop."""
    abs_path = _sanitize(body.path)
    if not os.path.lexists(abs_path):
        raise HTTPException(status_code=404, detail="Path not found")

    def _remove() -> None:
        # isdir() follows symlinks while rmtree() refuses them, so deleting a
        # link to a folder used to raise 500 and the entry could never be
        # removed. A symlink is always unlinked, never followed.
        if os.path.islink(abs_path):
            os.unlink(abs_path)
        elif os.path.isdir(abs_path):
            shutil.rmtree(abs_path)
        else:
            os.remove(abs_path)

    try:
        await asyncio.to_thread(_remove)
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc
    except OSError as exc:
        logger.error("delete failed for %s: %s", abs_path, exc)
        raise HTTPException(status_code=500, detail=f"Delete failed: {exc}") from exc
    broadcast_mutation(
        "delete_hard",
        os.path.dirname(abs_path),
        [{"name": os.path.basename(abs_path)}],
    )
    return {"ok": True, "path": abs_path}


@router.put("/rename")
async def rename_item(body: FileRenameRequest, request: Request) -> dict:
    """Rename a file or directory.

    Refuses to overwrite an existing sibling: ``os.rename`` would silently
    replace the target file (data loss), so a collision is a 409 instead. The
    check-then-rename is atomic via renameat2(RENAME_NOREPLACE) with a
    per-target lock fallback (#461), so concurrent renames of the same target
    cannot both succeed. The new name must stay inside the parent directory —
    ``/`` and ``\\`` are rejected, as are the names ``.`` and ``..`` (which
    would move the item out of the directory the UI thinks it is renaming in).
    """
    abs_path = _sanitize(body.path)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Path not found")
    new_name = (body.new_name or "").strip()
    if "/" in new_name or "\\" in new_name or not new_name or new_name in (".", ".."):
        logger.warning("Rename rejected for %s: invalid name %r", abs_path, body.new_name)
        raise HTTPException(status_code=400, detail="Invalid new name")
    new_path = os.path.join(os.path.dirname(abs_path), new_name)
    if os.path.abspath(new_path) == abs_path:
        return {"ok": True, "path": abs_path}  # unchanged — nothing to do
    if os.path.lexists(new_path):
        # Fast path for the common collision; the atomic rename below is the
        # actual guarantee against concurrent renames (#461 TOCTOU).
        logger.warning("Rename rejected: %s already exists (target of %s)", new_path, abs_path)
        raise HTTPException(status_code=409, detail=f"'{new_name}' already exists")
    try:
        rename_no_replace(abs_path, new_path)
    except FileExistsError:
        # Lost a race against a concurrent rename of the same target (#461).
        logger.warning("Rename rejected: %s already exists (target of %s)", new_path, abs_path)
        raise HTTPException(status_code=409, detail=f"'{new_name}' already exists") from None
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc
    except OSError as exc:
        logger.error("Rename failed %s → %s: %s", abs_path, new_path, exc)
        raise HTTPException(status_code=500, detail=f"Rename failed: {exc}") from exc
    # Notify other Files windows so the parent directory refreshes.
    broadcast_mutation(
        "rename",
        os.path.dirname(abs_path),
        [{"name": new_name, "old_name": os.path.basename(abs_path)}],
    )
    # Undo record (#45): renames were not reversible from the UI — the Trash
    # only covers delete. Never raises; a failed record may not fail the rename.
    file_undo.record_undo(_current_username(request), "rename", [{"src": abs_path, "dst": new_path}])
    return {"ok": True, "path": new_path}


@router.get("/download")
async def download_file(path: str = Query(...)) -> FileResponse:
    """Download a file as an attachment (own files or a received share)."""
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(abs_path, filename=os.path.basename(abs_path))


@router.get("/raw")
async def raw_file(path: str = Query(...)) -> FileResponse:
    """Serve a file inline (for preview / streaming).

    Starlette's ``FileResponse`` handles HTTP Range requests natively, so the
    browser can seek and stream large videos without downloading them first.

    The response is locked down: without ``nosniff`` an uploaded ``.html`` or
    ``.svg`` is served as an active document from the NAS origin, so anyone who
    can upload could run script with a victim's session. The sandbox CSP keeps
    such a document inert while images and video still render normally.
    """
    abs_path = _sanitize_read(path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        abs_path,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:",
        },
    )


@router.put("/content")
async def write_file_content(body: FileContentRequest) -> dict:
    """Write text content to an existing file (Text Editor save).

    The editor detects the source encoding on load (UTF-8, falling back to
    Latin-1) and sends it back here so round-trips preserve non-UTF-8 files.
    Binary editing is not supported — only plain-text content.
    """
    abs_path = _sanitize(body.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    # Conflict detection: the editor sends the mtime it saw at load time; if the
    # file changed on disk in the meantime (git pull, another editor, cron),
    # refuse to clobber it silently — the UI then offers reload/overwrite.
    if body.mtime is not None:
        try:
            cur_mtime = os.stat(abs_path).st_mtime
        except OSError as exc:
            raise HTTPException(status_code=404, detail="File not found") from exc
        if abs(cur_mtime - body.mtime) > 0.001:
            logger.info("Write to %s rejected: modified on disk (mtime %.6f → %.6f)", abs_path, body.mtime, cur_mtime)
            raise HTTPException(
                status_code=409,
                detail="File was modified on disk after it was opened",
            )
    enc = "latin-1" if body.encoding.lower() in ("latin-1", "latin1", "iso-8859-1") else "utf-8"

    def _atomic_write() -> None:
        """Write to a sibling temp file, fsync, then swap it in.

        Opening the real path with "w" truncated it immediately, so a crash, a
        UnicodeEncodeError or a full disk mid-write left the user with a
        zero-length source file. Runs in a thread — a 5 MB write on a busy mount
        used to block the event loop.
        """
        tmp = abs_path + ".ethos-tmp"
        try:
            with open(tmp, "w", encoding=enc) as f:
                f.write(body.content)
                f.flush()
                os.fsync(f.fileno())
            with contextlib.suppress(OSError):
                shutil.copymode(abs_path, tmp)
            os.replace(tmp, abs_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    try:
        await asyncio.to_thread(_atomic_write)
    except PermissionError as exc:
        raise _permission_denied(exc, abs_path) from exc
    except UnicodeEncodeError as e:
        # Client error (the text cannot be represented in the file's encoding).
        raise HTTPException(status_code=400, detail=f"Content is not valid {enc}: {e}") from e
    except OSError as e:
        logger.error("Write to %s failed: %s", abs_path, e)
        raise HTTPException(status_code=500, detail=f"Write failed: {e}") from e
    # Return the new mtime so the editor can keep its conflict-detection
    # baseline up to date without a second stat round-trip.
    try:
        new_mtime = os.stat(abs_path).st_mtime
    except OSError:
        new_mtime = None
    logger.info("Wrote %d bytes to %s", len(body.content.encode(enc)), abs_path)
    return {"ok": True, "path": abs_path, "bytes": len(body.content.encode(enc)), "mtime": new_mtime}
