"""EthOS NAS — Files Extract Router (HTTP endpoints)

REST:
- POST /api/files/extract — extract an archive next to itself or into a folder

Split out of routers/files.py in P2-03g (#204) to keep the core File Manager
router under its line budget. The extraction logic itself lives in
services/files_service.py (``extract_archive``); this module owns only the
endpoint, its request validation and the notification events.
"""

import asyncio
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from backend.models import FileExtractRequest
from backend.services import path_scope, system_deps
from backend.services.files_service import (
    MissingExtractor,
    broadcast_mutation,
    extract_archive,
    is_extractable_name,
)
from backend.routers.files import _permission_denied  # shared 403 explainer (routers→routers is allowed)

logger = logging.getLogger("ethos-nas.routers.files_extract")

router = APIRouter(dependencies=[Depends(path_scope.scope_request)])


def _sanitize(path: str) -> str:
    """Resolve to an absolute path and enforce the per-identity scope."""
    return path_scope.sanitize(path)


def _emit_extract_event(kind: str, title: str, message: str) -> None:
    """Emit a Notification Center event; never raises (notification failures must not break extraction)."""
    try:
        from backend.services.notifications_service import emit_event

        emit_event(kind, title, message=message, source="files")
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Failed to emit extract notification: %s", exc)


def _clean_extract_subfolder(value: str | None) -> str | None:
    """Validate the optional folder name of an extraction request."""
    if value is None:
        return None
    name = value.strip()
    if not name:
        return ""
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise HTTPException(status_code=400, detail="Folder name must not contain path separators")
    if len(name) > 200:
        raise HTTPException(status_code=400, detail="Folder name is too long (max 200 characters)")
    return name


@router.post("/extract", response_model=None)
async def extract_archive_api(body: FileExtractRequest) -> dict | JSONResponse:
    """Extract an archive — next to itself, or into a folder the user picks.

    Body: {path, dest_dir?, subfolder?, overwrite?, password?}.
    ``subfolder`` None → a folder named after the archive (collision-suffixed,
    never overwrites); "" → straight into ``dest_dir``; any other value → that
    folder. Split volumes (.part1.rar/.7z.001/.r00) resolve to their first
    volume. Runs in a worker thread; every path goes through the scope check.
    """
    abs_path = _sanitize(body.path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not is_extractable_name(abs_path):
        ext = Path(abs_path).suffix.lower()
        raise HTTPException(status_code=400, detail=f"Not a supported archive type ({ext or 'no extension'})")

    dest = _sanitize(body.dest_dir) if body.dest_dir else os.path.dirname(abs_path)
    if not os.path.isdir(dest):
        raise HTTPException(status_code=400, detail=f"Destination is not a directory: {dest}")
    subfolder = _clean_extract_subfolder(body.subfolder)

    try:
        result = await asyncio.to_thread(
            extract_archive,
            abs_path,
            dest_dir=dest,
            subfolder=subfolder,
            overwrite=bool(body.overwrite),
            password=body.password or None,
        )
    except MissingExtractor as exc:
        # Needs a host extractor that is not installed. The UI offers a one-click
        # admin install for `missing_requirement` instead of a dead end.
        logger.warning("Extraction needs host tools for %s: %s", abs_path, exc)
        _emit_extract_event("error", "Extraction failed", str(exc))
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "missing_requirement": exc.requirement,
                "hint": system_deps.install_hint(exc.requirement),
            },
        )
    except ValueError as exc:  # unsupported/corrupt/unsafe archive — client error
        logger.error("Extract failed for %s: %s", abs_path, exc)
        _emit_extract_event("error", "Extraction failed", str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        _emit_extract_event("error", "Extraction failed", f"Permission denied: {dest}")
        raise _permission_denied(exc, dest) from exc
    except Exception as exc:
        logger.error("Extract error for %s: %s", abs_path, exc, exc_info=True)
        _emit_extract_event("error", "Extraction failed", f"{abs_path}: {exc}")
        raise HTTPException(status_code=500, detail=f"Extraction failed: {exc}") from exc

    dest_dir = result["dest_dir"]
    count = result["extracted_count"]
    skipped = result.get("skipped") or []
    skipped_existing = int(result.get("skipped_existing") or 0)
    notes = []
    if skipped:
        notes.append(f"{len(skipped)} special file(s) skipped")
    if skipped_existing:
        notes.append(f"{skipped_existing} existing file(s) kept")
    skip_note = (" (" + ", ".join(notes) + ")") if notes else ""
    logger.info(
        "Extracted %s → %s (%d files%s, tool=%s)", abs_path, dest_dir, count, skip_note, result.get("tool") or "stdlib"
    )
    if skipped:
        logger.warning("Skipped special files in %s: %s", abs_path, ", ".join(skipped[:20]))
    broadcast_mutation(
        "extract",
        dest_dir,
        [{"name": os.path.basename(dest_dir) or dest_dir, "status": "ok"}],
    )
    _emit_extract_event(
        "success", "Archive extracted", f'"{os.path.basename(abs_path)}" → {dest_dir} ({count} files{skip_note})'
    )
    return {
        "ok": True,
        "dest_dir": dest_dir,
        "extracted_count": count,
        "skipped_count": len(skipped),
        "skipped": skipped[:20],  # cap the payload; full list is in the server log
        "skipped_existing": skipped_existing,
        "tool": result.get("tool") or "stdlib",
        "archive": result.get("archive") or abs_path,
    }
