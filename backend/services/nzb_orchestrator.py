"""NZB download orchestrator — core side for ticket #577.

Fetches segments via ``nzb_engine_client``, reassembles per-file, writes to
disk atomically, reports per-file errors, retries per-segment.
"""

import logging
import os
import threading
from pathlib import Path

from backend.services import nzb_engine_client, download_retry, json_store
from backend.services.download_config import load_config

logger = logging.getLogger("ethos-nas.services.nzb_orchestrator")


def _choose_server(cfg: dict) -> str:
    servers = cfg.get("nntp", {}).get("servers", [])
    if not servers:
        return ""
    # Use first configured server for simplicity
    return str(servers[0].get("name") or "")


def _ensure_dir(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)


def _write_atomic(dest: str, data: bytes) -> None:
    tmp = dest + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, dest)


def _fetch_segment(message_id: str, server_name: str, attempt: int) -> bytes:
    # Simple retry wrapper
    try:
        return nzb_engine_client.fetch_segment(message_id, server_name)
    except Exception as exc:
        if attempt < 3 and download_retry.is_retryable(str(exc)):
            logger.warning("Segment %s fetch failed (attempt %d): %s", message_id, attempt, exc)
            raise
        raise


def run_nzb_task(task: dict, stop_event: threading.Event, save_progress=None) -> None:
    """Worker entry point for kind='nzb' tasks.

    Updates task dict in place: status, speed, downloaded_bytes, per-file errors.
    Supports resume via task['_nzb_progress'] {file_idx, segment_idx}.
    """
    cfg = load_config()
    server_name = _choose_server(cfg)

    # Check engine availability early
    if not nzb_engine_client.is_installed():
        task["status"] = "error"
        task["error"] = nzb_engine_client.ENGINE_MISSING
        return

    nzb_meta = task.get("_nzb", {})
    files_meta = nzb_meta.get("files", [])
    if not files_meta:
        task["status"] = "error"
        task["error"] = "NZB metadata missing"
        return

    # Progress persistence
    prog = task.setdefault("_nzb_progress", {"file_idx": 0, "segment_idx": 0})
    file_idx = int(prog.get("file_idx", 0))
    seg_idx = int(prog.get("segment_idx", 0))

    total_bytes = 0
    downloaded_bytes = int(task.get("downloaded") or 0)

    # Prepare per-file entries
    files_out = []
    for f in files_meta:
        name = f.get("name")
        segments = f.get("segments", [])
        files_out.append({"name": name, "error": "", "segment_count": len(segments)})
        total_bytes += f.get("size", 0)

    task["_files"] = files_out
    task["status"] = "downloading"
    task["speed"] = 0

    # Process each file sequentially
    for idx, f in enumerate(files_meta):
        if idx < file_idx:
            continue
        if stop_event.is_set():
            task["status"] = "canceled"
            return
        name = f.get("name")
        segments = f.get("segments", [])
        if not segments:
            # Move to next file
            prog["file_idx"] = idx + 1
            prog["segment_idx"] = 0
            continue

        start_seg = seg_idx if idx == file_idx else 0
        # Sort segments by number for correct ordering
        segments = sorted(segments, key=lambda s: s.get("number", 0))
        # Target file path per-file inside task directory
        task_dir = task.get("path") or cfg.get("download_dir", "/tmp")
        file_path = os.path.join(task_dir, name)
        _ensure_dir(file_path)
        tmp_path = file_path + ".part"

        # Open temp file for appending (resume) or create new
        mode = "ab" if os.path.exists(tmp_path) and idx == file_idx else "wb"
        try:
            with open(tmp_path, mode) as fh:
                for s_idx in range(start_seg, len(segments)):
                    if stop_event.is_set():
                        task["status"] = "canceled"
                        return
                    seg = segments[s_idx]
                    message_id = seg.get("message_id")
                    if not message_id:
                        files_out[idx]["error"] = "missing message_id"
                        break
                    # Retry per segment
                    body = None
                    for attempt in range(1, 4):
                        try:
                            body = _fetch_segment(message_id, server_name, attempt)
                            fh.write(body)
                            downloaded_bytes += len(body)
                            task["downloaded"] = downloaded_bytes
                            # Update progress
                            prog["segment_idx"] = s_idx + 1
                            if save_progress:
                                try:
                                    save_progress()
                                except Exception:
                                    logger.warning("save_progress callback failed", exc_info=True)
                            break
                        except Exception as exc:
                            if attempt >= 3:
                                files_out[idx]["error"] = f"segment {seg.get('number')} failed: {exc}"
                                break
                            delay = download_retry.retry_delay(cfg, attempt)
                            logger.info("Retrying segment %s in %ds", message_id, delay)
                            import time
                            time.sleep(min(delay, 5))
                    else:
                        continue
                    if files_out[idx]["error"]:
                        break
                else:
                    # All segments fetched for this file
                    # Atomic rename
                    os.replace(tmp_path, file_path)
                    # Reset progress for next file
                    prog["file_idx"] = idx + 1
                    prog["segment_idx"] = 0
                    continue

            # If error occurred, keep temp file for resume
            if files_out[idx]["error"]:
                break
        except Exception as exc:
            files_out[idx]["error"] = f"write failed: {exc}"
            task["status"] = "error"
            task["error"] = f"Failed to write {name}: {exc}"
            return

    # Finalize
    if task.get("status") != "error":
        errors = [f for f in files_out if f.get("error")]
        if errors:
            task["status"] = "error"
            task["error"] = f"{len(errors)} file(s) failed"
        else:
            # Check if all files processed
            if prog.get("file_idx", 0) >= len(files_meta):
                task["status"] = "completed"
                task["downloaded"] = downloaded_bytes
            else:
                # Still in progress, keep downloading status
                task["status"] = "downloading"
                task["downloaded"] = downloaded_bytes
    task["speed"] = 0