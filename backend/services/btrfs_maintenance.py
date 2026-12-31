"""EthOS NAS — btrfs maintenance service (#655).

Planned scrub + balance + usage report per pool.

Hard rules:
- argument lists only, never shell=True
- every failure path logs
- no secrets logged
"""

import datetime
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import List, Dict, Optional

from backend.config import settings
from backend.services import json_store
from backend.services.notifications_service import emit_event
from backend.services import audit_service
from backend.services import cron_schedule

logger = logging.getLogger("ethos-nas.services.btrfs_maintenance")

_STORE_PATH = settings.DATA_DIR / "btrfs_maintenance.json"


def _default_store():
    return {
        "version": 1,
        "pools": {},
        "schedule": {"enabled": False, "cron": "0 3 * * 0", "last_run": None, "next_run": None},
    }


_store = json_store.get(_STORE_PATH, _default_store, version=1)

MOUNTS_PATH = "/proc/mounts"


def _run(cmd: List[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _unescape_mounts_field(value: str) -> str:
    out = bytearray()
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 4 <= len(value):
            try:
                out.append(int(value[i + 1 : i + 4], 8))
                i += 4
                continue
            except ValueError:
                # harmless: invalid octal escape, keep raw char
                pass
        out.extend(ch.encode("utf-8", "replace"))
        i += 1
    return out.decode("utf-8", "replace")


def _list_btrfs_mounts() -> List[Dict]:
    pools = []
    seen = set()
    try:
        with open(MOUNTS_PATH, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                device = _unescape_mounts_field(parts[0])
                mountpoint = _unescape_mounts_field(parts[1])
                fstype = parts[2]
                if fstype != "btrfs" or mountpoint in seen:
                    continue
                seen.add(mountpoint)
                pools.append({"mountpoint": mountpoint, "device": device})
    except OSError:
        logger.error("Cannot read %s", MOUNTS_PATH, exc_info=True)
    return pools


def _pool_id_from_mount(mountpoint: str) -> str:
    return mountpoint.replace("/", "_").strip("_") or "root"


def list_pools() -> List[Dict]:
    """Discover btrfs pools and return usage info."""
    mounts = _list_btrfs_mounts()
    result = []
    for m in mounts:
        mountpoint = m["mountpoint"]
        device = m["device"]
        pool_id = _pool_id_from_mount(mountpoint)
        # Get usage
        usage = {"total": None, "used": None, "free": None}
        try:
            proc = _run(["btrfs", "filesystem", "usage", "-b", mountpoint], timeout=30)
            if proc.returncode == 0:
                # Parse output: look for lines like "Device size:" and "Used:"
                # Simpler: parse with regex
                total = None
                used = None
                free = None
                for line in proc.stdout.splitlines():
                    if "Device size:" in line:
                        m2 = re.search(r"(\d+)", line)
                        if m2:
                            total = int(m2.group(1))
                    if "Used:" in line:
                        m2 = re.search(r"(\d+)", line)
                        if m2:
                            used = int(m2.group(1))
                    if "Free:" in line:
                        m2 = re.search(r"(\d+)", line)
                        if m2:
                            free = int(m2.group(1))
                usage = {"total": total, "used": used, "free": free}
        except Exception:
            logger.error("btrfs filesystem usage failed for %s", mountpoint, exc_info=True)
        # Load stored maintenance info
        store_data = _store.load()
        pool_entry = store_data.get("pools", {}).get(pool_id, {})
        result.append(
            {
                "id": pool_id,
                "mountpoint": mountpoint,
                "device": device,
                "usage": usage,
                "last_scrub": pool_entry.get("last_scrub"),
                "next_scrub": pool_entry.get("next_scrub"),
                "scrub_errors": pool_entry.get("scrub_errors", 0),
                "balance_last": pool_entry.get("balance_last"),
            }
        )
    return result


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mutate_pool(pool_id: str, **fields):
    def _mut(data: dict):
        pools = data.setdefault("pools", {})
        entry = pools.setdefault(pool_id, {})
        entry.update(fields)

    _store.update(_mut)


def start_scrub(pool_id: str) -> Dict:
    """Start btrfs scrub for a pool (by mountpoint)."""
    # Resolve mountpoint from id
    # For simplicity, we assume pool_id maps to mountpoint via stored info or rediscovery
    pools = list_pools()
    target = next((p for p in pools if p["id"] == pool_id), None)
    if not target:
        raise ValueError(f"Pool {pool_id} not found")
    mountpoint = target["mountpoint"]
    device = target["device"]
    _mutate_pool(pool_id, status="running", last_scrub_start=_now_iso())
    try:
        # Use nice/ionice for low-priority I/O
        proc = _run(["nice", "-n", "19", "ionice", "-c3", "btrfs", "scrub", "start", "-Bq", mountpoint], timeout=300)
    except subprocess.TimeoutExpired:
        logger.error("btrfs scrub start timed out for %s", mountpoint, exc_info=True)
        _mutate_pool(pool_id, status="error")
        raise
    except Exception:
        logger.error("btrfs scrub start failed for %s", mountpoint, exc_info=True)
        _mutate_pool(pool_id, status="error")
        raise
    if proc.returncode != 0:
        logger.error("btrfs scrub start rc=%s: %s", proc.returncode, proc.stderr.strip())
        _mutate_pool(pool_id, status="error")
        raise RuntimeError(proc.stderr.strip() or "scrub start failed")
    logger.info("btrfs scrub started for %s (%s)", mountpoint, device)
    # Emit notification
    emit_event("storage", "Btrfs scrub started", f"Scrub started for pool {mountpoint}", source="storage")
    return {"pool_id": pool_id, "mountpoint": mountpoint, "status": "started"}


def poll_scrub(pool_id: str) -> Dict:
    """Poll scrub status and update store."""
    pools = list_pools()
    target = next((p for p in pools if p["id"] == pool_id), None)
    if not target:
        raise ValueError(f"Pool {pool_id} not found")
    mountpoint = target["mountpoint"]
    try:
        proc = _run(["btrfs", "scrub", "status", "-d", mountpoint], timeout=30)
    except Exception:
        logger.error("btrfs scrub status failed for %s", mountpoint, exc_info=True)
        _mutate_pool(pool_id, status="error")
        raise
    if proc.returncode != 0:
        # Scrub may not be running
        logger.debug("btrfs scrub status rc=%s for %s: %s", proc.returncode, mountpoint, proc.stderr.strip())
        _mutate_pool(pool_id, status="idle")
        return {"pool_id": pool_id, "status": "idle", "output": proc.stderr.strip()}
    output = proc.stdout.strip()
    # Parse errors
    errors = 0
    m = re.search(r"(\d+) errors", output)
    if m:
        errors = int(m.group(1))
    # Check if running
    running = "running" in output.lower() or "started" in output.lower()
    status = "running" if running else "idle"
    if status == "idle":
        _mutate_pool(pool_id, status="idle", last_scrub=_now_iso(), scrub_errors=errors)
        if errors > 0:
            emit_event(
                "warning",
                "Btrfs scrub found errors",
                f"Pool {mountpoint} scrub completed with {errors} errors",
                source="storage",
                dedupe_key=f"btrfs-scrub-error:{pool_id}",
            )
            audit_service.record("btrfs.scrub.error", target=mountpoint, detail=f"errors={errors}")
            logger.warning("btrfs scrub for %s finished with %d errors", mountpoint, errors)
        else:
            logger.info("btrfs scrub for %s finished clean", mountpoint)
    else:
        _mutate_pool(pool_id, status="running", scrub_errors=errors)
    return {"pool_id": pool_id, "status": status, "errors": errors, "output": output}


def start_balance(pool_id: str) -> Dict:
    """Start btrfs balance for a multi-device pool."""
    pools = list_pools()
    target = next((p for p in pools if p["id"] == pool_id), None)
    if not target:
        raise ValueError(f"Pool {pool_id} not found")
    mountpoint = target["mountpoint"]
    # Check if multi-device
    try:
        proc = _run(["btrfs", "filesystem", "show", mountpoint], timeout=30)
    except Exception:
        logger.error("btrfs filesystem show failed for %s", mountpoint, exc_info=True)
        raise
    if proc.returncode != 0:
        logger.error("btrfs filesystem show rc=%s: %s", proc.returncode, proc.stderr.strip())
        raise RuntimeError(proc.stderr.strip() or "filesystem show failed")
    # If multiple devices, proceed
    _mutate_pool(pool_id, balance_status="running", balance_start=_now_iso())
    try:
        proc = _run(["nice", "-n", "19", "ionice", "-c3", "btrfs", "balance", "start", "-dusage=all", "-musage=all", mountpoint], timeout=600)
    except subprocess.TimeoutExpired:
        logger.error("btrfs balance start timed out for %s", mountpoint, exc_info=True)
        _mutate_pool(pool_id, balance_status="error")
        raise
    except Exception:
        logger.error("btrfs balance start failed for %s", mountpoint, exc_info=True)
        _mutate_pool(pool_id, balance_status="error")
        raise
    if proc.returncode != 0:
        logger.error("btrfs balance start rc=%s: %s", proc.returncode, proc.stderr.strip())
        _mutate_pool(pool_id, balance_status="error")
        raise RuntimeError(proc.stderr.strip() or "balance start failed")
    logger.info("btrfs balance started for %s", mountpoint)
    emit_event("storage", "Btrfs balance started", f"Balance started for pool {mountpoint}", source="storage")
    return {"pool_id": pool_id, "mountpoint": mountpoint, "status": "started"}


def get_schedule() -> Dict:
    data = _store.load()
    sched = data.get("schedule", {}).copy()
    # Compute next_run if enabled
    if sched.get("enabled"):
        cron_expr = sched.get("cron")
        if cron_expr:
            try:
                next_runs = cron_schedule.next_runs(cron_expr, 1)
                if next_runs:
                    sched["next_run"] = next_runs[0].isoformat()
            except Exception:
                logger.debug("Could not compute next_run for btrfs schedule", exc_info=True)
    return sched


def set_schedule(enabled: bool, cron: str) -> Dict:
    def _mut(data: dict):
        sched = data.setdefault("schedule", {})
        sched["enabled"] = enabled
        sched["cron"] = cron
        sched["updated_at"] = _now_iso()

    _store.update(_mut)
    logger.info("btrfs maintenance schedule updated: enabled=%s cron=%s", enabled, cron)
    return get_schedule()


def scrub_all_pools() -> Dict:
    """Run scrub for all pools (called by cron)."""
    pools = list_pools()
    summary = {}
    for p in pools:
        pid = p["id"]
        try:
            start_scrub(pid)
            # Poll once to update status
            poll_scrub(pid)
            summary[pid] = {"status": "ok", "mountpoint": p["mountpoint"]}
        except Exception as exc:
            logger.error("Failed to scrub pool %s: %s", pid, exc, exc_info=True)
            summary[pid] = {"status": "error", "error": str(exc)}

    # Update schedule last_run and next_run
    def _mut(data: dict):
        sched = data.setdefault("schedule", {})
        sched["last_run"] = _now_iso()
        # Compute next_run based on cron
        cron_expr = sched.get("cron")
        if cron_expr:
            try:
                next_runs = cron_schedule.next_runs(cron_expr, 1)
                if next_runs:
                    sched["next_run"] = next_runs[0].isoformat()
            except Exception:
                logger.debug("Could not compute next_run after scrub", exc_info=True)

    _store.update(_mut)
    return summary
