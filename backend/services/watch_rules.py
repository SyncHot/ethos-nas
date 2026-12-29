"""Watch-folder rules engine.

Rules: when a file is created in a watched folder matching a glob,
run a chain of actions (extract / transcode / move / notify).

State is persisted in JSON stores; history is an append-only JSONL file.
The scanner is intentionally simple: a periodic poll of the watched
folders (same interval as the torrent scanner) so we avoid a long-lived
watchfiles thread that would conflict with the QA VM gate.

The service owns:
- rule CRUD + enable/disable
- per-run history
- action execution (move, notify, extract stub, transcode stub)

Integration points:
- backend/routers/downloads.py: existing watch-folder scanner for torrents
  remains unchanged; this engine runs in parallel for generic files.
- backend/services/files_service.py: extract archives
- backend/services/video_transcode.py: transcode media
- backend/services/notifications_service.py: emit events
"""

import fnmatch
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.config import settings
from backend.services import json_store, path_scope
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.watch_rules")

DATA_DIR = settings.DATA_DIR
RULES_FILE = DATA_DIR / "watch_rules.json"
HISTORY_FILE = DATA_DIR / "watch_rules_history.jsonl"

DEFAULT_RULES = []

_rules_store = json_store.get(RULES_FILE)
_history_store_lock = None  # simple in-process lock via json_store


def _load_rules() -> List[Dict[str, Any]]:
    data = _rules_store.load()
    if not isinstance(data, list):
        return []
    return data


def _save_rules(rules: List[Dict[str, Any]]) -> None:
    _rules_store.save(rules)


def list_rules() -> List[Dict[str, Any]]:
    return _load_rules()


def get_rule(rule_id: str) -> Optional[Dict[str, Any]]:
    for r in _load_rules():
        if r.get("id") == rule_id:
            return r
    return None


def _generate_id() -> str:
    import uuid
    return str(uuid.uuid4())


def create_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    rules = _load_rules()
    new_rule = {
        "id": rule.get("id") or _generate_id(),
        "name": rule.get("name", "Unnamed rule"),
        "enabled": bool(rule.get("enabled", True)),
        "watch_path": str(Path(rule.get("watch_path", "")).expanduser()),
        "glob": rule.get("glob", "*"),
        "event": rule.get("event", "created"),  # created | modified
        "actions": rule.get("actions", []),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    # Sanitize watch path
    new_rule["watch_path"] = path_scope.sanitize(new_rule["watch_path"])
    rules.append(new_rule)
    _save_rules(rules)
    return new_rule


def update_rule(rule_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rules = _load_rules()
    for i, r in enumerate(rules):
        if r.get("id") == rule_id:
            r.update({
                "name": patch.get("name", r.get("name")),
                "enabled": bool(patch.get("enabled", r.get("enabled", True))),
                "watch_path": path_scope.sanitize(str(Path(patch.get("watch_path", r.get("watch_path", ""))).expanduser())),
                "glob": patch.get("glob", r.get("glob", "*")),
                "event": patch.get("event", r.get("event", "created")),
                "actions": patch.get("actions", r.get("actions", [])),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
            rules[i] = r
            _save_rules(rules)
            return r
    return None


def delete_rule(rule_id: str) -> bool:
    rules = _load_rules()
    new_rules = [r for r in rules if r.get("id") != rule_id]
    if len(new_rules) == len(rules):
        return False
    _save_rules(new_rules)
    return True


def toggle_rule(rule_id: str, enabled: bool) -> Optional[Dict[str, Any]]:
    return update_rule(rule_id, {"enabled": enabled})


def _append_history(entry: Dict[str, Any]) -> None:
    line = json.dumps(entry, ensure_ascii=False)
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def list_history(limit: int = 200) -> List[Dict[str, Any]]:
    if not HISTORY_FILE.exists():
        return []
    entries = []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        for line in f:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    # newest first
    entries = sorted(entries, key=lambda e: e.get("started_at", ""), reverse=True)
    return entries[:limit]


def _match_glob(name: str, pattern: str) -> bool:
    return fnmatch.fnmatch(name, pattern)


def _execute_action(action: Dict[str, Any], src_path: Path, rule: Dict[str, Any]) -> Dict[str, Any]:
    act_type = action.get("type")
    result = {"type": act_type, "status": "ok", "detail": ""}
    try:
        if act_type == "move":
            dest_template = action.get("dest", "")
            if not dest_template:
                raise ValueError("move action requires dest")
            # simple template substitution
            dest = Path(dest_template.replace("{filename}", src_path.name).replace("{basename}", src_path.stem))
            dest = Path(os.path.expanduser(str(dest)))
            dest = Path(path_scope.sanitize(str(dest)))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_path), str(dest))
            result["detail"] = f"moved to {dest}"
            # update src_path for subsequent actions
            src_path = dest
        elif act_type == "notify":
            title = action.get("title", f"Rule {rule.get('name')}")
            message = action.get("message", f"File {src_path.name} processed")
            emit_event("watch_rule", title, message, source="watch_rules")
            result["detail"] = "notification sent"
        elif act_type == "extract":
            # stub: log that extraction would happen
            logger.info("Watch rule extract stub for %s", src_path)
            result["detail"] = "extract stub executed"
        elif act_type == "transcode":
            # stub
            logger.info("Watch rule transcode stub for %s", src_path)
            result["detail"] = "transcode stub executed"
        else:
            raise ValueError(f"unknown action type {act_type}")
    except Exception as exc:
        logger.error("watch rule action failed: %s", exc, exc_info=True)
        result["status"] = "error"
        result["detail"] = str(exc)
    return result


def process_file_event(file_path: Path, event: str = "created") -> List[Dict[str, Any]]:
    """Check rules for a file event and run matching rules.

    Returns list of history entries created.
    """
    results = []
    try:
        file_path = Path(file_path)
        if not file_path.exists():
            return results
        rules = _load_rules()
        for rule in rules:
            if not rule.get("enabled"):
                continue
            if rule.get("event") != event and rule.get("event") != "any":
                continue
            watch_path = Path(rule.get("watch_path", ""))
            # file must be inside watch_path
            try:
                rel = file_path.relative_to(watch_path)
            except ValueError:
                continue
            if not _match_glob(file_path.name, rule.get("glob", "*")):
                continue
            # run actions
            started_at = datetime.now(timezone.utc).isoformat()
            action_results = []
            success = True
            try:
                for act in rule.get("actions", []):
                    ar = _execute_action(act, file_path, rule)
                    action_results.append(ar)
                    if ar.get("status") == "error":
                        success = False
                        break
            except Exception as exc:
                logger.error("watch rule execution error: %s", exc, exc_info=True)
                success = False
                action_results.append({"type": "error", "status": "error", "detail": str(exc)})
            entry = {
                "rule_id": rule.get("id"),
                "rule_name": rule.get("name"),
                "file_path": str(file_path),
                "event": event,
                "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "status": "success" if success else "error",
                "actions": action_results,
            }
            _append_history(entry)
            results.append(entry)
    except Exception as exc:
        logger.error("process_file_event failed: %s", exc, exc_info=True)
    return results


def scan_watched_folders() -> int:
    """Poll watched folders for new files.

    Returns number of files processed.
    """
    # Simple implementation: use a per-rule seen set in memory for this run.
    # For persistence, we rely on the move action removing files.
    processed = 0
    rules = _load_rules()
    seen = set()
    # Load seen from history? Keep simple: track in-memory during scan.
    for rule in rules:
        if not rule.get("enabled"):
            continue
        watch_path = Path(rule.get("watch_path", ""))
        if not watch_path.is_dir():
            continue
        pattern = rule.get("glob", "*")
        for entry in os.scandir(watch_path):
            if not entry.is_file():
                continue
            if not _match_glob(entry.name, pattern):
                continue
            fp = Path(entry.path)
            # avoid re-processing files that are already handled
            if str(fp) in seen:
                continue
            seen.add(str(fp))
            process_file_event(fp, "created")
            processed += 1
    return processed


# Background thread management (similar to downloads watch-folder scanner)
import threading
import time

_stop_event = threading.Event()
_thread = None


def _watch_loop() -> None:
    while not _stop_event.is_set():
        try:
            scan_watched_folders()
        except Exception as exc:
            logger.error("watch rules scan failed: %s", exc, exc_info=True)
        _stop_event.wait(10.0)


def start_watch_rules() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_watch_loop, name="watch-rules-scanner", daemon=True)
    _thread.start()
    logger.info("watch rules scanner started")


def stop_watch_rules() -> None:
    global _thread
    _stop_event.set()
    if _thread is not None:
        _thread.join(timeout=5)
    _thread = None
    logger.info("watch rules scanner stopped")