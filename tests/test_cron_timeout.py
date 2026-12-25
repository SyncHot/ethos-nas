#!/usr/bin/env python3
"""_write_crontab must not leak the `crontab -` child on timeout (#494).

Regression test for the Popen leak found by audit #433: Popen.communicate
(timeout=...) does NOT kill the child, so every timeout left `crontab -` alive
holding its stdin pipe. The fix routes through subprocess.run, which kills the
child when the timeout fires.

The test puts a fake slow `crontab` first on PATH (it records its own PID, then
execs sleep), shortens ``cron_router._CRONTAB_TIMEOUT`` and asserts the child is
dead after the call returns. The success and non-zero-exit paths are covered so
the non-timeout behaviour stays unchanged.

Run: .venv/bin/python tests/test_cron_timeout.py
"""

import os
import shutil
import signal
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="ethos-cron-timeout-test-")
os.environ.setdefault("ETHOS_DATA_DIR", _tmp)

from backend.routers import cron as cron_router  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _fake_crontab(bin_dir: Path, body: str) -> None:
    script = bin_dir / "crontab"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists but not ours — still "alive"
        return True
    return True


def main():
    bin_dir = Path(_tmp) / "bin"
    bin_dir.mkdir()
    pid_file = Path(_tmp) / "crontab.pid"
    old_path = os.environ.get("PATH", "")
    old_timeout = cron_router._CRONTAB_TIMEOUT
    spawned_pid = None

    os.environ["PATH"] = f"{bin_dir}:{old_path}"
    os.environ["FAKE_CRONTAB_PID_FILE"] = str(pid_file)
    cron_router._CRONTAB_TIMEOUT = 1  # keep the regression test fast

    try:
        # ── Timeout: the child must be killed, not leaked (#494) ────────────
        # `exec sleep` keeps the recorded PID as the process itself, so the
        # liveness check targets exactly the child crontab spawned.
        _fake_crontab(
            bin_dir,
            'printf "%s" "$$" > "$FAKE_CRONTAB_PID_FILE"\nexec sleep 30',
        )
        started = time.time()
        ok = cron_router._write_crontab("* * * * * echo hi\n")
        elapsed = time.time() - started
        check("timeout returns False", ok is False, f"returned {ok!r}")
        check("timeout fires at the shortened timeout", 0.5 <= elapsed < 10, f"elapsed={elapsed:.1f}s")

        spawned_pid = int(pid_file.read_text())
        # subprocess.run kills + reaps before TimeoutExpired propagates; poll
        # briefly in case the kernel hasn't finished reaping yet.
        deadline = time.time() + 5
        while _pid_alive(spawned_pid) and time.time() < deadline:
            time.sleep(0.1)
        check("crontab child killed on timeout (no leak)", not _pid_alive(spawned_pid), f"pid {spawned_pid} alive")

        # ── Success path unchanged ───────────────────────────────────────────
        pid_file.unlink(missing_ok=True)
        spawned_pid = None
        _fake_crontab(bin_dir, "cat > /dev/null\nexit 0")
        check("success path returns True", cron_router._write_crontab("* * * * * echo hi\n") is True)

        # ── Non-zero exit unchanged ──────────────────────────────────────────
        _fake_crontab(bin_dir, "cat > /dev/null\necho boom >&2\nexit 1")
        check("non-zero exit returns False", cron_router._write_crontab("* * * * * echo hi\n") is False)
    finally:
        # Hygiene: if the kill regressed, don't leave the fake child behind.
        if spawned_pid is not None and _pid_alive(spawned_pid):
            try:
                os.kill(spawned_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        cron_router._CRONTAB_TIMEOUT = old_timeout
        os.environ["PATH"] = old_path

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
