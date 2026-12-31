"""EthOS NAS — Resource Metrics History Service

Background sampler that records system and per-process metrics into a
SQLite ring buffer with configurable retention (24 h – 90 days). Data is
aggregated from existing sources (psutil, net_stats_service) and exposed
via /api/metrics/* for the Overview / Network history charts.

Store file: <DATA_DIR>/metrics.db
Tables:
  system_samples(id, ts, cpu_percent, cpu_per_core, memory_used, memory_total,
                  memory_percent, swap_used, swap_total, swap_percent,
                  disk_read_bytes, disk_write_bytes, net_rx_bytes, net_tx_bytes)
  process_samples(id, ts, pid, name, display_name, cpu_percent, memory_rss,
                  memory_percent, username, cmdline)

Retention is enforced by a configurable days window (settings.METRICS_RETENTION_DAYS,
default 7). Pruning runs on each sample and on demand.
"""

import asyncio
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.metrics_history_service")

_DB_PATH = Path(settings.DATA_DIR) / "metrics.db"
_LOCK = threading.Lock()

_MAX_SYSTEM_SAMPLES = 10000
_MAX_PROCESS_SAMPLES = 50000

def _now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())

def _connect() -> sqlite3.Connection:
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), timeout=5, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

def _init_db() -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS system_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    cpu_percent REAL,
                    cpu_per_core TEXT,
                    memory_used INTEGER,
                    memory_total INTEGER,
                    memory_percent REAL,
                    swap_used INTEGER,
                    swap_total INTEGER,
                    swap_percent REAL,
                    disk_read_bytes INTEGER,
                    disk_write_bytes INTEGER,
                    net_rx_bytes INTEGER,
                    net_tx_bytes INTEGER
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS process_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    pid INTEGER NOT NULL,
                    name TEXT,
                    display_name TEXT,
                    cpu_percent REAL,
                    memory_rss INTEGER,
                    memory_percent REAL,
                    username TEXT,
                    cmdline TEXT
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sys_ts ON system_samples(ts DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_proc_ts ON process_samples(ts DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_proc_pid ON process_samples(pid)")
            conn.commit()
        finally:
            conn.close()

_init_db()

def _prune_old(retention_days: int) -> None:
    cutoff = _now_ts() - retention_days * 86400
    conn = _connect()
    try:
        conn.execute("DELETE FROM system_samples WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM process_samples WHERE ts < ?", (cutoff,))
        conn.commit()
    finally:
        conn.close()

def _sample_system() -> dict:
    try:
        cpu_percent = psutil.cpu_percent(interval=None)
        cpu_per_core = psutil.cpu_percent(percpu=True, interval=None)
    except Exception:
        cpu_percent = 0.0
        cpu_per_core = []
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    try:
        disk_io = psutil.disk_io_counters()
        if disk_io:
            disk_read = int(disk_io.read_bytes)
            disk_write = int(disk_io.write_bytes)
        else:
            disk_read = 0
            disk_write = 0
    except Exception:
        disk_read = 0
        disk_write = 0
    try:
        net_io = psutil.net_io_counters()
        if net_io:
            net_rx = int(net_io.bytes_recv)
            net_tx = int(net_io.bytes_sent)
        else:
            net_rx = 0
            net_tx = 0
    except Exception:
        net_rx = 0
        net_tx = 0
    return {
        "ts": _now_ts(),
        "cpu_percent": cpu_percent,
        "cpu_per_core": json.dumps(cpu_per_core),
        "memory_used": int(vm.used),
        "memory_total": int(vm.total),
        "memory_percent": float(vm.percent),
        "swap_used": int(sw.used),
        "swap_total": int(sw.total),
        "swap_percent": float(sw.percent),
        "disk_read_bytes": disk_read,
        "disk_write_bytes": disk_write,
        "net_rx_bytes": net_rx,
        "net_tx_bytes": net_tx,
    }

def _sample_processes(limit: int = 200) -> list[dict]:
    samples = []
    # Prime cpu_percent
    for proc in psutil.process_iter():
        try:
            proc.cpu_percent(interval=None)
        except Exception:
            # Access denied or process gone — expected noise
            pass
    # Small pause to get delta
    # Avoid blocking sampler too long
    try:
        procs = psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_info", "memory_percent", "cmdline"])
    except Exception:
        return samples
    for proc in procs:
        try:
            info = proc.as_dict(attrs=["pid", "name", "username", "cpu_percent", "memory_info", "memory_percent", "cmdline"])
            mem = info.get("memory_info")
            if not mem:
                continue
            samples.append({
                "ts": _now_ts(),
                "pid": int(info["pid"]),
                "name": info.get("name") or "",
                "display_name": info.get("name") or "",
                "cpu_percent": float(info.get("cpu_percent") or 0.0),
                "memory_rss": int(mem.rss),
                "memory_percent": float(info.get("memory_percent") or 0.0),
                "username": info.get("username") or "",
                "cmdline": " ".join(info.get("cmdline") or [])[:400]
            })
        except Exception:
            continue
    # Keep only top by memory for storage efficiency
    samples.sort(key=lambda s: s["memory_rss"], reverse=True)
    return samples[:limit]

def record_sample() -> None:
    retention = getattr(settings, "METRICS_RETENTION_DAYS", 7)
    retention = max(1, min(90, int(retention)))
    sys_s = _sample_system()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("""
                INSERT INTO system_samples
                (ts, cpu_percent, cpu_per_core, memory_used, memory_total, memory_percent,
                 swap_used, swap_total, swap_percent, disk_read_bytes, disk_write_bytes,
                 net_rx_bytes, net_tx_bytes)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                sys_s["ts"], sys_s["cpu_percent"], sys_s["cpu_per_core"],
                sys_s["memory_used"], sys_s["memory_total"], sys_s["memory_percent"],
                sys_s["swap_used"], sys_s["swap_total"], sys_s["swap_percent"],
                sys_s["disk_read_bytes"], sys_s["disk_write_bytes"],
                sys_s["net_rx_bytes"], sys_s["net_tx_bytes"]
            ))
            # Process samples
            procs = _sample_processes(limit=150)
            for p in procs:
                conn.execute("""
                    INSERT INTO process_samples
                    (ts, pid, name, display_name, cpu_percent, memory_rss, memory_percent, username, cmdline)
                    VALUES (?,?,?,?,?,?,?,?,?)
                """, (
                    p["ts"], p["pid"], p["name"], p["display_name"],
                    p["cpu_percent"], p["memory_rss"], p["memory_percent"],
                    p["username"], p["cmdline"]
                ))
            conn.commit()
            # Prune
            _prune_old(retention)
        finally:
            conn.close()

def get_system_history(hours: int = 168) -> dict:
    retention = getattr(settings, "METRICS_RETENTION_DAYS", 7)
    hours = max(1, min(retention * 24, int(hours)))
    cutoff = _now_ts() - hours * 3600
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("""
                SELECT ts, cpu_percent, memory_percent, swap_percent, net_rx_bytes, net_tx_bytes
                FROM system_samples WHERE ts >= ? ORDER BY ts ASC
            """, (cutoff,))
            rows = cur.fetchall()
        finally:
            conn.close()
    samples = []
    prev_rx = prev_tx = None
    prev_ts = None
    for ts, cpu, mem_pct, swap_pct, rx, tx in rows:
        samples.append({
            "ts": ts,
            "cpu_percent": cpu,
            "memory_percent": mem_pct,
            "swap_percent": swap_pct,
        })
    return {"hours": hours, "samples": samples}

def get_process_history(pid: int | None = None, hours: int = 168) -> dict:
    retention = getattr(settings, "METRICS_RETENTION_DAYS", 7)
    hours = max(1, min(retention * 24, int(hours)))
    cutoff = _now_ts() - hours * 3600
    with _LOCK:
        conn = _connect()
        try:
            if pid:
                cur = conn.execute("""
                    SELECT ts, pid, name, display_name, cpu_percent, memory_rss, memory_percent
                    FROM process_samples WHERE ts >= ? AND pid = ? ORDER BY ts ASC
                """, (cutoff, pid))
            else:
                cur = conn.execute("""
                    SELECT ts, pid, name, display_name, cpu_percent, memory_rss, memory_percent
                    FROM process_samples WHERE ts >= ? ORDER BY ts ASC LIMIT 5000
                """, (cutoff,))
            rows = cur.fetchall()
        finally:
            conn.close()
    return {"hours": hours, "samples": [
        {"ts": ts, "pid": pid_, "name": name, "display_name": disp, "cpu_percent": cpu_, "memory_rss": mem_rss, "memory_percent": mem_pct}
        for ts, pid_, name, disp, cpu_, mem_rss, mem_pct in rows
    ]}

def export_csv() -> bytes:
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute("SELECT * FROM system_samples ORDER BY ts DESC LIMIT 10000")
            rows = cur.fetchall()
            col_names = [d[0] for d in conn.execute("SELECT * FROM system_samples LIMIT 0").description]
        finally:
            conn.close()
    import csv, io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(col_names)
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode("utf-8")

_task = None

async def _loop() -> None:
    interval = getattr(settings, "METRICS_INTERVAL", 60)
    while True:
        try:
            await asyncio.to_thread(record_sample)
        except Exception as exc:
            logger.error("Metrics history sampling failed: %s", exc)
        await asyncio.sleep(max(15, int(interval)))

def start_metrics_sampler() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())

async def stop_metrics_sampler() -> None:
    global _task
    if _task:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            # Expected on shutdown — task was cancelled
            pass
        _task = None