#!/usr/bin/env python3
"""Regression — Overview surfaces backend failures instead of stale silence (#100).

Static guard: every fetch path in overview.js logs via core/logger.js and the
status pill flips to a degraded tone after sustained failures, recovering on
success. The dynamic check boots an isolated instance, opens Overview, then
kills the backend: the pill must change within a few poll ticks and come back
when the server is restarted.

Run:  .venv/bin/python tests/test_overview_degraded.py
      (self-spawn — no server needed; skips without playwright/chromium)
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OVERVIEW_JS = ROOT / "frontend" / "static" / "apps" / "overview.js"
DATA = tempfile.mkdtemp(prefix="ethos-overview-deg-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "overview-deg-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

FAILURES: list[str] = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(base: str, timeout: float = 45) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def part_a_static() -> int:
    print("\nPart A — static guard (overview.js failure paths)")
    src = OVERVIEW_JS.read_text(encoding="utf-8")

    # No bare catch without logging (the `stop()` cleanup catch is exempt).
    bare = re.findall(r"catch\s*\(_\)\s*\{[^}]*\}", src)
    unchecked = [b for b in bare if "already gone" not in b]
    check("no unlogged bare catch in overview.js", not unchecked, "; ".join(unchecked)[:200])

    check("logError imported from core/logger.js",
          "import { logError } from '../core/logger.js';" in src)
    for fn in ("_tick", "_loadContainers", "_loadHealth"):
        body = re.search(rf"async function {fn}\(\)[\s\S]*?\n\}}", src)
        check(f"{fn} logs on failure", bool(body) and "logError(" in (body.group(0) if body else ""), fn)

    check("status pill degrades after sustained failures",
          "Stale · backend unreachable" in src and "_FAIL_THRESHOLD" in src)
    check("pill recovers on success", "_noteSuccess" in src and "Live · WebSocket" in src)
    return 0 if not FAILURES else 1


def part_b_dynamic() -> int:
    print("\nPart B — dynamic (backend killed → pill degrades, restart → recovers)")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [SKIP] playwright not installed")
        return 77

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
            check("server boots", False, (proc.stderr.read() if proc.stderr else "")[-500:])
            return 1

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(headless=True)
            except Exception as exc:
                print(f"  [SKIP] chromium unavailable ({exc})")
                return 77

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = context.new_page()
            page.goto(base)
            try:
                from ui_wait import wait_for_js
                wait_for_js(page, "() => typeof openApp === 'function'", timeout=20_000)
            except Exception:
                pass
            page.evaluate("openApp('overview')")
            try:
                page.wait_for_selector('[data-testid="window-overview"]', timeout=15_000)
            except Exception:
                check("overview window opens", False)
                browser.close()
                return 1
            check("overview window opens", True)

            # Wait for the first successful paint (hostname filled in).
            deadline = time.time() + 20
            painted = False
            while time.time() < deadline:
                text = page.locator('[data-testid="overview-hostname"]').inner_text() or ""
                if text and text != "—":
                    painted = True
                    break
                time.sleep(0.5)
            check("dashboard paints on a healthy backend", painted)

            # Kill the backend — the pill must degrade within a few ticks.
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            status_sel = '[data-testid="overview-status"]'
            degraded = False
            deadline = time.time() + 45
            while time.time() < deadline:
                try:
                    text = page.locator(status_sel).inner_text() or ""
                except Exception:
                    text = ""
                if "Stale" in text or "unreachable" in text:
                    degraded = True
                    break
                time.sleep(1)
            check("status pill degrades when the backend dies", degraded,
                  "no 'Stale'/'unreachable' within 45 s")

            # Restart the backend on the same port — recovery must repaint.
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=ROOT,
                env=os.environ.copy(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            recovered = wait_ready(base, timeout=60)
            check("server restarts on the same port", recovered)
            if recovered:
                repainted = False
                deadline = time.time() + 30
                while time.time() < deadline:
                    try:
                        text = page.locator(status_sel).inner_text() or ""
                    except Exception:
                        text = ""
                    if "Live" in text or "Polling" in text:
                        repainted = True
                        break
                    time.sleep(1)
                check("pill recovers after the backend returns", repainted,
                      "no 'Live'/'Polling' within 30 s")
            browser.close()
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(DATA, ignore_errors=True)
    return 0 if not FAILURES else 1


def main() -> int:
    rc = part_a_static()
    if rc:
        print("=" * 50)
        print(f"RESULT: FAIL ({len(FAILURES)} checks failed)")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    rc = part_b_dynamic()
    if rc == 77:
        print("=" * 50)
        print("RESULT: SKIP (UI part unavailable)")
        return 77
    print("=" * 50)
    if FAILURES:
        print(f"RESULT: FAIL ({len(FAILURES)} checks failed)")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
