"""UPS self-test scheduling (#716).

Read-only probe of NUT `upsc` already provides test result/date.
This service adds a configurable schedule to log a self-test event
periodically and emit a notification. Actual NUT self-test initiation
requires `upscmd` with credentials, which EthOS does not manage; the
schedule here is best-effort logging of the UPS's own self-test cadence
and a dry-run reminder for operators.

Hard rules:
  * store via json_store (versioned, migrate callable)
  * never raise out of the checker tick
  * notifications via emit_event
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from backend.config import settings
from backend.services import json_store, ups_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.ups_self_test_service")

DATA_FILE = settings.DATA_DIR / "ups_self_test.json"
SCHEMA_VERSION = 1

_CHECK_INTERVAL_SECONDS = 3600.0  # check hourly

_STORE = json_store.get(
    DATA_FILE,
    lambda: {"version": SCHEMA_VERSION, "enabled": False, "interval_days": 7, "last_run": None},
    version=SCHEMA_VERSION,
    migrate=lambda fv, tv, data: data,
)

_task: Optional[asyncio.Task] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_schedule() -> dict:
    data = _STORE.load()
    return {
        "enabled": bool(data.get("enabled")),
        "interval_days": int(data.get("interval_days") or 7),
        "last_run": data.get("last_run"),
    }


def update_schedule(payload: dict) -> dict:
    enabled = bool(payload.get("enabled", False))
    interval = int(payload.get("interval_days", 7))
    if interval < 1 or interval > 365:
        raise ValueError("interval_days must be between 1 and 365")

    def _mutate(store: dict) -> dict:
        store["enabled"] = enabled
        store["interval_days"] = interval
        return store

    _STORE.update(_mutate)
    logger.info("UPS self-test schedule updated: enabled=%s interval=%sd", enabled, interval)
    return get_schedule()


def _should_run(now: datetime, last_run: Optional[str], interval_days: int) -> bool:
    if not last_run:
        return True
    try:
        last = datetime.fromisoformat(last_run)
    except Exception:
        return True
    return now - last >= timedelta(days=interval_days)


async def _tick() -> None:
    cfg = get_schedule()
    if not cfg.get("enabled"):
        return
    # Probe UPS to get current test info
    try:
        ups = await asyncio.to_thread(ups_service.probe)
    except Exception:
        logger.error("UPS self-test probe failed", exc_info=True)
        return

    now = datetime.now(timezone.utc)
    if _should_run(now, cfg.get("last_run"), cfg.get("interval_days", 7)):
        # Log scheduled self-test check
        test_result = ups.get("test_result") or "unknown"
        test_date = ups.get("test_date") or "—"
        logger.info(
            "UPS self-test schedule triggered (interval=%sd). Current test result: %s, date: %s",
            cfg.get("interval_days"),
            test_result,
            test_date,
        )
        emit_event(
            "info",
            "UPS self-test schedule",
            f"Self-test check performed. Last UPS test result: {test_result} ({test_date}).",
            source="ups-self-test",
            dedupe_key="ups-self-test-schedule",
        )

        # Update last_run
        def _mutate(store: dict) -> dict:
            store["last_run"] = _now_iso()
            return store

        _STORE.update(_mutate)


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("UPS self-test checker failed: %s", exc, exc_info=True)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)


def start_checker() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    logger.info("UPS self-test checker starting (interval=%.0fs)", _CHECK_INTERVAL_SECONDS)
    _task = asyncio.create_task(_loop())


async def stop_checker() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            # harmless: task cancelled intentionally
            pass
        _task = None
