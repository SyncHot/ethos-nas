"""Cache-hit analytics for debrid downloads.

Tracks per-task cache outcome and aggregates totals for the UI.
Store: <DATA_DIR>/debrid_analytics.json
Schema: {
  "total_tasks": int,
  "cached_tasks": int,
  "uncached_tasks": int,
  "cache_hit_ratio": float,
  "tasks": [ { "task_id": str, "provider": str, "url": str, "cached": bool, "checked_at": int } ]
}
"""
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.debrid_analytics")

_DATA_FILE = settings.DATA_DIR / "debrid_analytics.json"
_STORE = json_store.get(_DATA_FILE, lambda: {"total_tasks": 0, "cached_tasks": 0, "uncached_tasks": 0, "tasks": []}, version=1)


def _recompute(data=None) -> None:
    if data is None:
        data = _STORE.load()
    tasks = data.get("tasks") or []
    total = len(tasks)
    cached = sum(1 for t in tasks if t.get("cached") is True)
    uncached = sum(1 for t in tasks if t.get("cached") is False)
    data["total_tasks"] = total
    data["cached_tasks"] = cached
    data["uncached_tasks"] = uncached
    data["cache_hit_ratio"] = (cached / total) if total else 0.0
    # keep tasks capped
    if len(tasks) > 5000:
        tasks[:] = tasks[-5000:]
    _STORE.save(data)


def record(task_id: str, provider: str, url: str, cached: bool | None) -> None:
    """Record cache outcome for a debrid task."""
    data = _STORE.load()
    tasks: List[Dict[str, Any]] = data.get("tasks") or []
    # update existing
    for t in tasks:
        if t.get("task_id") == task_id:
            t["cached"] = cached
            t["checked_at"] = int(time.time())
            break
    else:
        tasks.append({
            "task_id": task_id,
            "provider": provider,
            "url": url,
            "cached": cached,
            "checked_at": int(time.time()),
        })
    data["tasks"] = tasks
    _recompute(data)


def stats() -> Dict[str, Any]:
    """Return aggregated cache-hit stats."""
    data = _STORE.load()
    return {
        "total_tasks": data.get("total_tasks", 0),
        "cached_tasks": data.get("cached_tasks", 0),
        "uncached_tasks": data.get("uncached_tasks", 0),
        "cache_hit_ratio": data.get("cache_hit_ratio", 0.0),
    }


def recent(limit: int = 50) -> List[Dict[str, Any]]:
    data = _STORE.load()
    tasks = data.get("tasks") or []
    # newest first
    tasks_sorted = sorted(tasks, key=lambda t: t.get("checked_at", 0), reverse=True)
    return tasks_sorted[:limit]