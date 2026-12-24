#!/usr/bin/env python3
"""Venv liveness probe for running packages (no server, no real process).

`_supervise` only restarts a venv service that *exited*; a wedged process whose
health port stopped answering must be caught by `package_runtime.check_liveness_once`
(#456). The test drives the transition logic with a fake handle and a controllable
`_probe`: failures below the limit stay quiet, the threshold emits one deduped
`error` event plus a bounded restart (cooldown + RESTART_LIMIT/RESTART_WINDOW),
a healthy probe resets the counter, and stopping/exited/uninstalled services are
skipped.
"""

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-package-liveness-"))
os.environ["ETHOS_DATA_DIR"] = str(TMP / "data")
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from backend.services import package_runtime as rt  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


class _FakeProc:
    def __init__(self):
        self.returncode = None


RECORDS = {
    "demo": {
        "id": "demo",
        "name": "Demo",
        "runtime": "venv",
        "healthcheck": {"path": "/health"},
    }
}
PROBE = {"ok": True}
events: list[dict] = []
restarts: list[str] = []

rt.emit_event = lambda kind, title, message, **kw: events.append(
    {"kind": kind, "title": title, "message": message, **kw}
)


async def _fake_restart(pkg_id):
    restarts.append(pkg_id)
    return {"package": pkg_id, "status": "running"}


rt.restart = _fake_restart
rt.packages_store.get_package = lambda pkg_id: RECORDS.get(pkg_id)
rt._probe = lambda port, path: PROBE["ok"]

handle = rt._Handle(package_id="demo", process=_FakeProc(), port=18999)  # type: ignore[arg-type]
rt._HANDLES["demo"] = handle


def run_once() -> dict:
    return asyncio.run(rt.check_liveness_once())


def fail_n(n: int) -> None:
    PROBE["ok"] = False
    for _ in range(n):
        run_once()


def main() -> int:
    # ── Healthy stays quiet ──────────────────────────────────────────────────
    state = run_once()
    check("healthy probe is silent", events == [] and restarts == [], f"{events} {restarts}")
    check("healthy probe records no failures", not state.get("demo", {}).get("failures"), str(state))

    # ── Below the limit: counted, no action ──────────────────────────────────
    fail_n(rt.LIVENESS_FAIL_LIMIT - 1)
    state = rt._load_liveness()
    check(
        "failures below the limit stay quiet",
        events == [] and restarts == [] and state["demo"]["failures"] == rt.LIVENESS_FAIL_LIMIT - 1,
        f"{events} {restarts} {state}",
    )
    PROBE["ok"] = True
    state = run_once()
    check("a healthy probe resets the counter", not state["demo"]["failures"], str(state))

    # ── Threshold: one deduped event + one restart ───────────────────────────
    fail_n(rt.LIVENESS_FAIL_LIMIT)
    check(
        "threshold emits one error event with a dedupe key",
        len(events) == 1 and events[0]["kind"] == "error" and events[0]["dedupe_key"] == "pkg-unhealthy:demo",
        str(events),
    )
    check("threshold triggers exactly one restart", restarts == ["demo"], str(restarts))
    state = rt._load_liveness()
    check(
        "restart is counted and failures reset",
        state["demo"]["restarts"] == 1 and not state["demo"]["failures"],
        str(state),
    )

    # ── Cooldown: no restart storm while the port stays dead ─────────────────
    fail_n(rt.LIVENESS_FAIL_LIMIT)
    check(
        "cooldown suppresses a second immediate restart",
        restarts == ["demo"] and len(events) == 2,
        f"{restarts} {events}",
    )

    # ── Bounded: RESTART_LIMIT within the window, then give up ───────────────
    now = time.time()
    state = rt._load_liveness()
    state["demo"] = {
        "failures": 0,
        "restarts": rt.RESTART_LIMIT,
        "window_start": now,
        "last_restart": now - rt.LIVENESS_RESTART_COOLDOWN - 1,
    }
    rt._save_liveness(state)
    fail_n(rt.LIVENESS_FAIL_LIMIT)
    check(
        "giving up after RESTART_LIMIT — no further restart",
        restarts == ["demo"],
        str(restarts),
    )
    check("giving up still reports the event", len(events) == 3, str(events[-1:]))

    # A fresh window resets the counter, so a later wedge can be restarted again.
    state = rt._load_liveness()
    state["demo"]["window_start"] = now - rt.RESTART_WINDOW - 1
    rt._save_liveness(state)
    fail_n(rt.LIVENESS_FAIL_LIMIT)
    check(
        "a new window allows one more restart",
        restarts == ["demo", "demo"],
        str(restarts),
    )

    # ── Skipped handles ──────────────────────────────────────────────────────
    events.clear()
    restarts.clear()
    rt._save_liveness({})
    handle.stopping = True
    fail_n(rt.LIVENESS_FAIL_LIMIT + 1)
    check("a stopping service is not probed", events == [] and restarts == [], f"{events} {restarts}")
    handle.stopping = False
    handle.process.returncode = 1  # type: ignore[misc]
    fail_n(rt.LIVENESS_FAIL_LIMIT + 1)
    check("an exited service is left to the supervisor", events == [] and restarts == [], f"{events} {restarts}")
    handle.process.returncode = None  # type: ignore[misc]

    del RECORDS["demo"]
    fail_n(rt.LIVENESS_FAIL_LIMIT + 1)
    check("an uninstalled package is skipped", events == [] and restarts == [], f"{events} {restarts}")
    RECORDS["demo"] = {
        "id": "demo",
        "name": "Demo",
        "runtime": "venv",
        "healthcheck": {"path": "/health"},
    }

    # ── Monitor start/stop smoke ─────────────────────────────────────────────
    async def _monitor_cycle() -> bool:
        rt.start_liveness_monitor()
        await asyncio.sleep(0.05)
        started = rt._liveness_task is not None and not rt._liveness_task.done()
        await rt.stop_liveness_monitor()
        return started and rt._liveness_task is None

    check("monitor starts and stops cleanly", asyncio.run(_monitor_cycle()))

    # ── State file is a versioned json_store under DATA_DIR ──────────────────
    store_file = TMP / "data" / "packages" / "venv-liveness.json"
    check("state persisted through json_store", store_file.is_file(), str(store_file))

    rt._HANDLES.clear()
    shutil.rmtree(TMP, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
