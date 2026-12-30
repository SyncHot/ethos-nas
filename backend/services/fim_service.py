"""File Integrity Monitoring (FIM) service.

Rules are stored in JSON, baseline hashes are computed on demand,
drift detection alerts via notifications, and per-folder WORM toggle
is implemented via chattr +i / -i.

State files:
- fim_rules.json   : rules list
- fim_history.jsonl: drift alerts
- fim_baseline.json: hashes per rule
"""

import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.config import settings
from backend.services import json_store, path_scope
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.fim_service")

DATA_DIR = settings.DATA_DIR
RULES_FILE = DATA_DIR / "fim_rules.json"
BASELINE_FILE = DATA_DIR / "fim_baseline.json"
HISTORY_FILE = DATA_DIR / "fim_history.jsonl"

_rules_store = json_store.get(RULES_FILE)
_baseline_store = json_store.get(BASELINE_FILE)


def _load_rules() -> List[Dict[str, Any]]:
    data = _rules_store.load()
    return data if isinstance(data, list) else []


def _save_rules(rules: List[Dict[str, Any]]) -> None:
    _rules_store.save(rules)


def _load_baseline() -> Dict[str, Any]:
    data = _baseline_store.load()
    return data if isinstance(data, dict) else {}


def _save_baseline(data: Dict[str, Any]) -> None:
    _baseline_store.save(data)


def _generate_id() -> str:
    import uuid

    return str(uuid.uuid4())


def list_rules() -> List[Dict[str, Any]]:
    return _load_rules()


def get_rule(rule_id: str) -> Optional[Dict[str, Any]]:
    for r in _load_rules():
        if r.get("id") == rule_id:
            return r
    return None


def create_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    rules = _load_rules()
    new_rule = {
        "id": rule.get("id") or _generate_id(),
        "name": rule.get("name", "Unnamed FIM rule"),
        "path": path_scope.sanitize(str(Path(rule.get("path", "")).expanduser())),
        "enabled": bool(rule.get("enabled", True)),
        "worm_enabled": bool(rule.get("worm_enabled", False)),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    rules.append(new_rule)
    _save_rules(rules)
    return new_rule


def update_rule(rule_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rules = _load_rules()
    for i, r in enumerate(rules):
        if r.get("id") == rule_id:
            r.update(
                {
                    "name": patch.get("name", r.get("name")),
                    "path": path_scope.sanitize(str(Path(patch.get("path", r.get("path", ""))).expanduser())),
                    "enabled": bool(patch.get("enabled", r.get("enabled", True))),
                    "worm_enabled": bool(patch.get("worm_enabled", r.get("worm_enabled", False))),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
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
    entries = sorted(entries, key=lambda e: e.get("timestamp", ""), reverse=True)
    return entries[:limit]


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_baseline(rule_id: str) -> Dict[str, Any]:
    rule = get_rule(rule_id)
    if not rule:
        raise ValueError("Rule not found")
    path = Path(rule.get("path", ""))
    if not path.exists():
        raise ValueError("Path does not exist")
    baseline = _load_baseline()
    hashes = {}
    for root, dirs, files in os.walk(path):
        for name in files:
            fp = Path(root) / name
            try:
                rel = str(fp.relative_to(path))
                hashes[rel] = _hash_file(fp)
            except Exception as exc:
                logger.warning("FIM baseline skip %s: %s", fp, exc)
    baseline[rule_id] = {
        "rule_name": rule.get("name"),
        "path": str(path),
        "hashes": hashes,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_baseline(baseline)
    logger.info("FIM baseline computed for rule %s (%d files)", rule_id, len(hashes))
    return baseline[rule_id]


def _scan_rule(rule: Dict[str, Any]) -> List[Dict[str, Any]]:
    path = Path(rule.get("path", ""))
    if not path.exists():
        return []
    baseline = _load_baseline()
    rule_baseline = baseline.get(str(rule.get("id") or ""), {})
    stored_hashes = rule_baseline.get("hashes", {})
    drifts = []
    for root, dirs, files in os.walk(path):
        for name in files:
            fp = Path(root) / name
            try:
                rel = str(fp.relative_to(path))
                current_hash = _hash_file(fp)
                previous = stored_hashes.get(rel)
                if previous is None:
                    # new file
                    drifts.append(
                        {
                            "file": str(fp),
                            "type": "created",
                            "hash": current_hash,
                        }
                    )
                elif previous != current_hash:
                    drifts.append(
                        {
                            "file": str(fp),
                            "type": "modified",
                            "previous_hash": previous,
                            "current_hash": current_hash,
                        }
                    )
            except Exception as exc:
                logger.warning("FIM scan skip %s: %s", fp, exc)
    # check deleted files
    existing = set()
    for root, dirs, files in os.walk(path):
        for name in files:
            fp = Path(root) / name
            rel = str(fp.relative_to(path))
            existing.add(rel)
    for rel in stored_hashes:
        if rel not in existing:
            drifts.append(
                {
                    "file": str(path / rel),
                    "type": "deleted",
                    "previous_hash": stored_hashes[rel],
                }
            )
    return drifts


def scan_all() -> Dict[str, Any]:
    results = []
    for rule in _load_rules():
        if not rule.get("enabled"):
            continue
        drifts = _scan_rule(rule)
        if drifts:
            entry = {
                "rule_id": rule.get("id"),
                "rule_name": rule.get("name"),
                "path": rule.get("path"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "drift_count": len(drifts),
                "drifts": drifts,
            }
            _append_history(entry)
            emit_event(
                kind="fim_drift",
                title=f"FIM drift detected: {rule.get('name')}",
                message=f"{len(drifts)} file(s) changed in {rule.get('path')}",
                source="fim",
            )
            results.append(entry)
    return {"scanned": len(_load_rules()), "alerts": len(results), "results": results}


def _run_chattr(args: List[str]) -> bool:
    try:
        subprocess.run(["chattr"] + args, check=True, capture_output=True)
        return True
    except Exception as exc:
        logger.error("chattr failed %s: %s", args, exc)
        return False


def enable_worm(rule_id: str) -> bool:
    rule = get_rule(rule_id)
    if not rule:
        raise ValueError("Rule not found")
    path = Path(rule.get("path", ""))
    if not path.exists():
        raise ValueError("Path does not exist")
    ok = _run_chattr(["+i", str(path)])
    if ok:
        update_rule(rule_id, {"worm_enabled": True})
        emit_event(kind="fim_worm", title="WORM enabled", message=f"WORM enabled for {rule.get('path')}", source="fim")
    return ok


def disable_worm(rule_id: str) -> bool:
    rule = get_rule(rule_id)
    if not rule:
        raise ValueError("Rule not found")
    path = Path(rule.get("path", ""))
    ok = _run_chattr(["-i", str(path)])
    if ok:
        update_rule(rule_id, {"worm_enabled": False})
        emit_event(
            kind="fim_worm", title="WORM disabled", message=f"WORM disabled for {rule.get('path')}", source="fim"
        )
    return ok


# background scanner
import threading
import time

_stop_event = threading.Event()
_thread = None


def _watch_loop() -> None:
    while not _stop_event.is_set():
        try:
            scan_all()
        except Exception as exc:
            logger.error("FIM scan failed: %s", exc, exc_info=True)
        _stop_event.wait(60.0)


def start_fim() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_watch_loop, name="fim-scanner", daemon=True)
    _thread.start()
    logger.info("FIM scanner started")


def stop_fim() -> None:
    global _thread
    _stop_event.set()
    if _thread is not None:
        _thread.join(timeout=5)
    _thread = None
    logger.info("FIM scanner stopped")
