#!/usr/bin/env python3
"""Storage → Shares WebDAV toggle guard (#514, backend #513).

Boots an isolated EthOS instance (temp ETHOS_DATA_DIR), opens the Storage app
with route fixtures for ``/api/storage/shares`` and ``/api/shares/webdav``, and
verifies the per-share WebDAV column:

- a share whose path matches an enabled WebDAV share renders the "on" tag and
  a Disable button; every other share renders an Enable WebDAV button,
- clicking Enable POSTs ``{name, path}`` to ``/api/shares/webdav`` (name is
  sanitised to the backend rule), clicking Disable DELETEs by name,
- both actions refresh the shares view afterwards,
- no uncaught page errors during the whole flow.

Requires Playwright (`pip install -r requirements-dev.txt`). Skips when the
browser runtime is missing.

Run:  .venv/bin/python tests/test_shares_webdav_ui.py
"""

import os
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
DATA = tempfile.mkdtemp(prefix="ethos-shares-webdav-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "shares-webdav-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from backend.routers.auth import _create_token  # noqa: E402
from ui_wait import wait_for_js  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok and detail else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(base: str) -> bool:
    end = time.time() + 45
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


# Fixture shares — top-level folders under the shared roots (#451 shape).
SHARES_FIXTURE = {
    "shares": [
        {
            "key": "mnt/photos",
            "name": "photos",
            "root": "/mnt",
            "path": "/mnt/photos",
            "used_bytes": 1024,
            "limit_bytes": 0,
            "percent": None,
        },
        {
            "key": "mnt/docs",
            "name": "docs",
            "root": "/mnt",
            "path": "/mnt/docs",
            "used_bytes": 2048,
            "limit_bytes": 0,
            "percent": None,
        },
    ]
}

# "photos" is already enabled on the backend; "docs" is not.
WEBDAV_STATE = {"shares": [{"name": "photos", "path": "/mnt/photos", "enabled": True}]}


def main() -> int:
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

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("playwright is not installed — skipping")
            return 0

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:  # browser binary missing
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1400, "height": 900})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            calls = {"post": [], "delete": [], "shares_renders": 0}

            def _route(route):
                url = route.request.url
                if "/api/storage/shares" in url and route.request.method == "GET":
                    calls["shares_renders"] += 1
                    route.fulfill(status=200, content_type="application/json", body=_json(SHARES_FIXTURE))
                    return
                if "/api/shares/webdav" not in url:
                    route.fallback()
                    return
                method = route.request.method
                if method == "GET":
                    route.fulfill(status=200, content_type="application/json", body=_json(WEBDAV_STATE))
                elif method == "POST":
                    import json as _json_mod

                    calls["post"].append(_json_mod.loads(route.request.post_data or "{}"))
                    route.fulfill(
                        status=201,
                        content_type="application/json",
                        body='{"name":"docs","path":"/mnt/docs","enabled":true}',
                    )
                elif method == "DELETE":
                    calls["delete"].append(url.rsplit("/", 1)[-1])
                    route.fulfill(status=200, content_type="application/json", body='{"name":"photos","removed":true}')
                else:
                    route.fallback()

            page.route("**/api/storage/shares**", _route)
            page.route("**/api/shares/webdav**", _route)

            page.add_init_script(f"localStorage.setItem('token', {token!r});")
            page.goto(base)
            wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
            page.wait_for_timeout(1200)
            page.evaluate("window.openApp('storage')")
            page.wait_for_selector('[data-testid="storage-tab-shares"]', timeout=15000)
            page.click('[data-testid="storage-tab-shares"]')
            page.wait_for_selector('[data-testid="storage-shares-row-mnt/photos"]', timeout=15000)

            # Column state: photos enabled, docs not.
            check(
                "enabled share shows the WebDAV 'on' tag",
                page.locator('[data-testid="storage-share-webdav-on-mnt/photos"]').count() == 1,
            )
            check(
                "disabled share shows an Enable WebDAV button",
                page.locator('[data-webdav-enable="mnt/docs"]').count() == 1,
            )

            # Enable flow: click → POST {name, path} → view refresh.
            renders_before = calls["shares_renders"]
            page.click('[data-webdav-enable="mnt/docs"]')
            deadline = time.time() + 15
            while time.time() < deadline and not calls["post"]:
                page.wait_for_timeout(200)
            check("Enable POSTs to /api/shares/webdav", len(calls["post"]) == 1, f"calls={calls['post']}")
            if calls["post"]:
                body = calls["post"][0]
                check(
                    "POST carries a backend-safe name and the share path",
                    body.get("name") == "docs" and body.get("path") == "/mnt/docs",
                    f"body={body}",
                )
            deadline = time.time() + 15
            while time.time() < deadline and calls["shares_renders"] <= renders_before:
                page.wait_for_timeout(200)
            check("view refreshes after Enable", calls["shares_renders"] > renders_before)

            # Disable flow: click → DELETE by name → view refresh.
            renders_before = calls["shares_renders"]
            page.click('[data-webdav-disable="photos"]')
            deadline = time.time() + 15
            while time.time() < deadline and not calls["delete"]:
                page.wait_for_timeout(200)
            check(
                "Disable DELETEs /api/shares/webdav/{name}", calls["delete"] == ["photos"], f"calls={calls['delete']}"
            )
            deadline = time.time() + 15
            while time.time() < deadline and calls["shares_renders"] <= renders_before:
                page.wait_for_timeout(200)
            check("view refreshes after Disable", calls["shares_renders"] > renders_before)

            # No silent failures: no uncaught page errors during the whole flow.
            check("no page errors during the toggle flow", not errors, "; ".join(errors[:3]))
            browser.close()

        return 1 if FAILURES else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)


def _json(obj) -> str:
    import json

    return json.dumps(obj)


if __name__ == "__main__":
    sys.exit(main())
