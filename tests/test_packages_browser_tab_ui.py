#!/usr/bin/env python3
"""Browser apps tab smoke (Playwright, EPIC ethos-nas#604 / #605).

Boots an isolated EthOS instance with a local (unverified) package source
carrying one download-only browser extension package, then verifies through
the real UI: the "Browser apps" tab lists the extension card with a Download
link and the artifact sha256, the detail dialog shows load-unpacked
instructions instead of install actions, the Available tab does not list the
extension, and the install API refuses browser packages with 400. No NAS, no
network — same hermetic pattern as test_packages_ui.py.

Run: .venv/bin/python tests/test_packages_browser_tab_ui.py
"""

import functools
import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from ui_wait import wait_for_js

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-browser-tab-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(TMP / "data"),
        "ETHOS_JWT_SECRET": "browser-tab-test-secret",
        "ETHOS_PACKAGES_ALLOW_INSECURE": "1",
        "ETHOS_PACKAGES_ALLOW_PRIVATE": "1",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        "ETHOS_PACKAGES_MIN_FREE_MB": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


PKG_ID = "ethos-chrome-downloader"
ZIP_NAME = "ethos-nas-downloader-1.2.0.zip"


def make_repo(port: int) -> Path:
    repo = TMP / "repo"
    pkg = repo / PKG_ID
    pkg.mkdir(parents=True, exist_ok=True)
    # A minimal but real extension zip (manifest.json inside, like a Chrome
    # extension package) — the card only links to it; nothing is installed.
    zip_path = pkg / ZIP_NAME
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"manifest_version": 3, "name": "EthOS NAS Downloader"}))
        zf.writestr("background.js", "// stub\n")
    (pkg / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">'
        '<rect width="256" height="256" rx="56" fill="#2563eb"/></svg>',
        encoding="utf-8",
    )
    manifest = {
        "schema": 2,
        "id": PKG_ID,
        "name": "EthOS NAS Downloader",
        "version": "1.2.0",
        "description": "Send download links from any page to the EthOS Download Manager.",
        "icon": "📥",
        "category": "tools",
        "author": "EthOS",
        "runtime": "files",
        "browser": {"target": "chrome", "artifact": ZIP_NAME},
        "files": [
            {
                "url": f"http://127.0.0.1:{port}/{PKG_ID}/icon.svg",
                "sha256": sha(pkg / "icon.svg"),
                "path": "icon.svg",
            },
            {
                "url": f"http://127.0.0.1:{port}/{PKG_ID}/{ZIP_NAME}",
                "sha256": sha(zip_path),
                "path": ZIP_NAME,
            },
        ],
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    index = {
        "schema": 2,
        "name": "Browser Tab Test Repo",
        "packages": [
            {
                "id": PKG_ID,
                "name": "EthOS NAS Downloader",
                "version": "1.2.0",
                "description": manifest["description"],
                "icon": "📥",
                "category": "tools",
                "author": "EthOS",
                "manifest_url": f"http://127.0.0.1:{port}/{PKG_ID}/manifest.json",
                "manifest_sha256": sha(pkg / "manifest.json"),
                "channel": "stable",
                "browser": {
                    "target": "chrome",
                    "artifact": ZIP_NAME,
                    "url": f"http://127.0.0.1:{port}/{PKG_ID}/{ZIP_NAME}",
                    "sha256": sha(zip_path),
                },
            }
        ],
    }
    (repo / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return repo


def main() -> int:
    app_port, repo_port = free_port(), free_port()
    repo = make_repo(repo_port)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(repo))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", repo_port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    token = _create_token("browser-tab", "browser-tab", "admin")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(app_port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{app_port}"
    try:
        end = time.time() + 60
        while time.time() < end:
            try:
                urllib.request.urlopen(base + "/api/system/status", timeout=2)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    break
            except OSError:
                time.sleep(0.3)
        if proc.poll() is not None:
            print((proc.stderr.read() if proc.stderr else "")[-2000:], file=sys.stderr)
            return 1

        def api(method: str, path: str, body: dict | None = None) -> int:
            req = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode() if body is not None else None,
                method=method,
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10):
                    return 200
            except urllib.error.HTTPError as exc:
                return exc.code

        status = api(
            "POST",
            "/api/packages/registry/sources",
            {"url": f"http://127.0.0.1:{repo_port}/index.json", "name": "Browser tab repo", "trust": "unverified"},
        )
        check("source added", status in (200, 201), str(status))

        # The install API must refuse a browser package before any job starts.
        status = api("POST", "/api/packages/install", {"package_id": PKG_ID})
        check("install API refuses browser packages (400)", status == 400, str(status))

        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1400, "height": 900})
            ctx.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('packages')")

            # Browser apps tab first — the grid appearing proves the catalog
            # (with the browser entry) loaded.
            page.locator('[data-testid="pkg-tab-browser"]').click()
            grid = page.locator('[data-testid="pkg-browser-grid"]')
            grid.wait_for(timeout=15000)
            check("browser grid renders", grid.is_visible())
            card = page.locator(f'[data-testid="pkg-card-{PKG_ID}"]')
            check("extension card renders", card.is_visible())
            dl = page.locator(f'[data-testid="pkg-browser-download-{PKG_ID}"]')
            href = dl.get_attribute("href") or ""
            check("download link points at the zip", href.endswith(ZIP_NAME), href)
            check("download link has the download attribute", dl.get_attribute("download") is not None)
            card_text = card.inner_text()
            check("card shows the artifact sha256 prefix", "sha256:" in card_text, card_text[:120])
            page.screenshot(path=str(TMP / "browser-tab.png"))

            # Detail dialog: load-unpacked instructions, no install actions.
            # Click the title — the card center can land on the download link.
            card.locator("h2").click()
            modal = page.locator('[data-testid="ethos-modal"]')
            modal.wait_for(timeout=10000)
            body_text = modal.inner_text()
            check("detail shows chrome://extensions instructions", "chrome://extensions" in body_text)
            check("detail shows Load unpacked", "Load unpacked" in body_text)
            check("detail has no Install button", modal.locator('button:has-text("Install")').count() == 0)
            page.screenshot(path=str(TMP / "browser-detail.png"))
            modal.locator('[data-testid="modal-form-ok"]').click()
            page.wait_for_timeout(300)

            # Back on Available the extension must not be listed as installable.
            page.locator('[data-testid="pkg-tab-available"]').click()
            page.wait_for_timeout(800)
            check(
                "Available tab hides browser packages",
                page.locator(f'[data-testid="pkg-card-{PKG_ID}"]').count() == 0,
            )

            check("no page errors", not errors, "; ".join(errors[:3]))
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        httpd.server_close()

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    print(f"screenshots: {TMP}/browser-tab.png, {TMP}/browser-detail.png")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())