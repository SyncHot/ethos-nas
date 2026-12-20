"""EthOS NAS — shrink an existing music library (ffmpeg, in place, one at a time).

New downloads already land as 128 kbps m4a (the ``ethos-music-engine`` package
caps the format), but a library that was filled before that can still hold
100 MB files. This worker walks the per-user music folder, re-encodes everything
above a size threshold to a smaller AAC and replaces the file atomically:

* the temp file is only moved over the original after ffmpeg succeeded **and**
  the result is smaller, so a failed conversion never loses audio;
* the ``<file>.meta.json`` sidecar stays untouched (title, artist, video_id);
* files at or below the threshold are skipped — a normal 4-minute 128 kbps track
  is ~4 MB and is never re-encoded again;
* one job per user at a time, progress in ``snapshot()``, wired to the shared
  task registry so the UI can show it.

Runs off the event loop (``asyncio.to_thread``) because ffmpeg is blocking.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

from backend.services import music_library

logger = logging.getLogger("ethos-nas.services.music_optimize")

# A 4-minute song at 128 kbps is ~4 MB; 8 MB already means something is heavy.
DEFAULT_THRESHOLD_MB = 8
MIN_THRESHOLD_MB = 2
MAX_THRESHOLD_MB = 500
DEFAULT_BITRATE_KBPS = 96
ALLOWED_BITRATES = (64, 96, 128)
FFMPEG_TIMEOUT = 900


class MusicOptimizeRequest(BaseModel):
    """`{"threshold_mb": 8, "bitrate": 96}` — shrink files above the threshold."""

    model_config = {"extra": "forbid"}
    threshold_mb: int = Field(default=8, ge=2, le=500)
    bitrate: int = Field(default=96)


_state: Dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "skipped": 0,
    "failed": 0,
    "saved": 0,
    "current": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "bitrate": DEFAULT_BITRATE_KBPS,
    "threshold_mb": DEFAULT_THRESHOLD_MB,
    "errors": [],
}
_lock = asyncio.Lock()


def snapshot() -> Dict[str, Any]:
    """Current (or last finished) job — JSON-friendly."""
    return {
        **{k: v for k, v in _state.items() if k != "errors"},
        "errors": list(_state["errors"])[:10],
    }


def _candidates(folder: Path, threshold_bytes: int) -> List[Path]:
    out: List[Path] = []
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError:
        return out
    root = folder.resolve()
    for path in entries:
        try:
            resolved = path.resolve()
            # Never leave the library folder, even if a symlink points outside.
            if resolved.parent != root:
                logger.warning("music optimize: pomijam %s (poza biblioteką)", path)
                continue
            if not resolved.is_file() or resolved.suffix.lower() not in music_library.AUDIO_EXTS:
                continue
            if resolved.stat().st_size > threshold_bytes:
                out.append(resolved)
        except OSError:
            continue
    return out


def _shrink_one(path: Path, bitrate: int) -> Dict[str, Any]:
    """Re-encode one file in place. Returns ``{ok, saved, error}``."""
    if not shutil.which("ffmpeg"):
        return {"ok": False, "saved": 0, "error": "ffmpeg nie jest zainstalowany"}
    before = path.stat().st_size
    temp = path.with_name(f"{path.stem}.optimize.m4a")
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-vn",
        "-map_metadata",
        "0",
        "-c:a",
        "aac",
        "-b:a",
        f"{bitrate}k",
        "-movflags",
        "+faststart",
        str(temp),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=FFMPEG_TIMEOUT)
        after = temp.stat().st_size
        if after <= 0 or after >= before:
            temp.unlink(missing_ok=True)
            return {"ok": False, "saved": 0, "error": "wynik nie jest mniejszy"}
        target = path.with_suffix(".m4a")
        temp.replace(target)
        if target != path:
            path.unlink(missing_ok=True)  # e.g. old .webm/.opus source
        # Keep the sidecar next to the new name so the title survives.
        old_meta = path.with_name(path.name + ".meta.json")
        new_meta = target.with_name(target.name + ".meta.json")
        if old_meta.exists() and old_meta != new_meta:
            old_meta.replace(new_meta)
        _stamp_meta(new_meta, bitrate, before, after)
        return {"ok": True, "saved": before - after, "error": ""}
    except (subprocess.SubprocessError, OSError) as exc:
        temp.unlink(missing_ok=True)
        return {"ok": False, "saved": 0, "error": str(exc)[:200]}


def _stamp_meta(meta_file: Path, bitrate: int, before: int, after: int) -> None:
    """Record the conversion in the sidecar (best effort — audio is what matters)."""
    if not meta_file.is_file():
        return
    try:
        meta = json.loads(meta_file.read_text())
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(meta, dict):
        return
    meta["optimized_at"] = int(time.time())
    meta["optimized_bitrate"] = bitrate
    meta["optimized_from_bytes"] = before
    meta["size"] = after
    try:
        meta_file.write_text(json.dumps(meta, indent=2))
    except OSError:
        logger.warning("music optimize: could not update %s", meta_file)


async def run_job(threshold_mb: int, bitrate: int) -> None:
    """Background worker — one file at a time, progress in ``_state``."""
    folder = await asyncio.to_thread(music_library.music_dir)
    threshold_bytes = max(MIN_THRESHOLD_MB, min(MAX_THRESHOLD_MB, threshold_mb)) * 1024 * 1024
    files = await asyncio.to_thread(_candidates, folder, threshold_bytes)
    _state.update(
        {
            "running": True,
            "total": len(files),
            "done": 0,
            "skipped": 0,
            "failed": 0,
            "saved": 0,
            "current": "",
            "started_at": time.time(),
            "finished_at": 0.0,
            "bitrate": bitrate,
            "threshold_mb": threshold_mb,
            "errors": [],
        }
    )
    logger.info("music optimize: %d plików > %d MB w %s", len(files), threshold_mb, folder)
    for path in files:
        _state["current"] = path.name
        result = await asyncio.to_thread(_shrink_one, path, bitrate)
        if result["ok"]:
            _state["done"] += 1
            _state["saved"] += int(result["saved"])
        else:
            _state["failed"] += 1
            if len(_state["errors"]) < 10:
                _state["errors"].append(f"{path.name}: {result['error']}")
            logger.warning("music optimize: %s — %s", path.name, result["error"])
    await asyncio.to_thread(music_library.invalidate_cache)
    _state.update({"running": False, "current": "", "finished_at": time.time()})
    logger.info(
        "music optimize: gotowe — %d zmienionych, %d błędów, %.1f MB mniej",
        _state["done"],
        _state["failed"],
        _state["saved"] / (1024 * 1024),
    )


async def start(threshold_mb: int = DEFAULT_THRESHOLD_MB, bitrate: int = DEFAULT_BITRATE_KBPS) -> Dict[str, Any]:
    """Start a job; raises ``RuntimeError`` when one is already running."""
    global _task
    async with _lock:
        if _state["running"]:
            raise RuntimeError("optymalizacja już trwa")
        # Claim the job and echo the request back; run_job fills the counters once
        # it has scanned the folder (the UI polls the status endpoint).
        _state.update(
            {
                "running": True,
                "total": 0,
                "done": 0,
                "skipped": 0,
                "failed": 0,
                "saved": 0,
                "current": "",
                "started_at": time.time(),
                "finished_at": 0.0,
                "bitrate": bitrate,
                "threshold_mb": threshold_mb,
                "errors": [],
            }
        )
        from backend.services import task_registry

        _task = task_registry.spawn(run_job(threshold_mb, bitrate), name="music-optimize")
    return snapshot()


async def start_validated(threshold_mb: int, bitrate: int) -> Dict[str, Any]:
    """Validate the request and start a job (the router's 422/409 mapping lives here)."""
    if bitrate not in ALLOWED_BITRATES:
        raise HTTPException(
            status_code=422,
            detail=f"Dozwolone bitraty: {', '.join(str(b) for b in ALLOWED_BITRATES)}",
        )
    try:
        return await start(threshold_mb, bitrate)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


_task: Optional[asyncio.Task] = None
