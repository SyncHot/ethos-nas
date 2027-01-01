#!/usr/bin/env python3
"""Simple behavioral test for FIM/Watch Rules UI changes.

Starts isolated EthOS instance, fetches static JS files via HTTP and verifies
that the new patterns (showConfirm, emptyState, skeletonRows) are present and
window.confirm is removed.
"""

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402

DATA = "/tmp/ethos-fim-ui-behavior-simple"
os.makedirs(DATA, exist_ok=True)
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "fim-ui-behavior-simple",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(base):
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except Exception as e:
            # HTTPError 401 means server is up
            if isinstance(e, urllib.error.HTTPError) and e.code == 401:
                return True
        time.sleep(0.3)
    return False


def main():
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = _create_token("admin", "admin", "admin")

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        if not wait_ready(base):
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            return 1

        # Fetch fim.js
        url_fim = f"{base}/static/apps/fim.js"
        with urllib.request.urlopen(url_fim, timeout=10) as resp:
            fim_src = resp.read().decode("utf-8")
        has_showConfirm = "showConfirm" in fim_src
        has_emptyState = "emptyState" in fim_src
        has_skeleton = "skeletonRows" in fim_src
        has_window_confirm = "window.confirm(" in fim_src or "confirm('Delete rule?')" in fim_src
        check("FIM uses showConfirm", has_showConfirm, "showConfirm not found")
        check("FIM uses emptyState", has_emptyState, "emptyState not found")
        check("FIM uses skeletonRows", has_skeleton, "skeletonRows not found")
        check("FIM no longer uses window.confirm", not has_window_confirm, "window.confirm still present")

        # Fetch watch_rules.js
        url_wr = f"{base}/static/apps/watch_rules.js"
        with urllib.request.urlopen(url_wr, timeout=10) as resp:
            wr_src = resp.read().decode("utf-8")
        has_showConfirm_wr = "showConfirm" in wr_src
        has_emptyState_wr = "emptyState" in wr_src
        has_skeleton_wr = "skeletonRows" in wr_src
        has_window_confirm_wr = "window.confirm(" in wr_src or "confirm('Delete rule?')" in wr_src
        check("Watch Rules uses showConfirm", has_showConfirm_wr)
        check("Watch Rules uses emptyState", has_emptyState_wr)
        check("Watch Rules uses skeletonRows", has_skeleton_wr)
        check("Watch Rules no longer uses window.confirm", not has_window_confirm_wr)

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    if FAILURES:
        print(f"\nFAILED checks: {FAILURES}")
        return 1
    print("\nAll checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
