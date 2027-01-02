#!/usr/bin/env python3
"""Package Center localized metadata (en/pl) — rendered card DOM."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402

DATA = tempfile.mkdtemp(prefix="ethos-pkgs-i18n-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "pkgs-i18n-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402

CATALOG = [
    {
        "id": "demo-app",
        "name": "Demo App",
        "version": "1.0.0",
        "description": "English description",
        "category": "tools",
        "author": "Test",
        "channel": "stable",
        "i18n": {
            "default": "en",
            "metadata": {
                "pl": {"name": "Aplikacja Demo", "description": "Polski opis"}
            },
        },
    }
]
FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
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


def set_locale(base: str, token: str, locale: str) -> None:
    req = urllib.request.Request(
        base + "/api/system/user-preferences",
        data=json.dumps({"locale": locale}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=5).read()


def main() -> int:
    if os.environ.get("ETHOS_TEST_BASE"):
        print("ETHOS_TEST_BASE is set — skipping self-spawned packages i18n UI test")
        return 77
    try:
        from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
    except ImportError:
        print("playwright is not installed — skipping")
        return 77

    token = _create_token("admin", "admin", "admin")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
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
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                def open_catalog(locale: str):
                    set_locale(base, token, locale)
                    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.route(
                        "**/api/packages/registry/browse*",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"packages": CATALOG}),
                        ),
                    )
                    page.route(
                        "**/api/packages/registry/sources",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sources": [{"url": "https://example.test/index.json", "name": "Test", "trust": "signed", "enabled": True}]}),
                        ),
                    )
                    page.route(
                        "**/api/packages",
                        lambda route: route.fulfill(
                            status=200, content_type="application/json", body='{"packages": []}'
                        ),
                    )
                    page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
                    page.goto(base, wait_until="domcontentloaded")
                    wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
                    page.evaluate("window.openApp('packages')")
                    page.wait_for_selector('[data-testid="pkg-card-demo-app"]', timeout=20000)
                    text = page.inner_text('[data-testid="pkg-card-demo-app"]')
                    ctx.close()
                    return text, errors

                en_text, en_errors = open_catalog("en")
                check("Package Center card keeps canonical en name", "Demo App" in en_text, en_text)
                check("Package Center card keeps canonical en description", "English description" in en_text, en_text)
                check("en catalog has no JS errors", not en_errors, "; ".join(en_errors))

                pl_text, pl_errors = open_catalog("pl")
                check("Package Center card uses pl metadata name", "Aplikacja Demo" in pl_text, pl_text)
                check("Package Center card uses pl metadata description", "Polski opis" in pl_text, pl_text)
                check("Package Center card hides raw en name in pl", "Demo App" not in pl_text, pl_text)
                check("pl catalog has no JS errors", not pl_errors, "; ".join(pl_errors))
            finally:
                browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s): {FAILURES}")
        return 1
    print("\nAll Package Center i18n UI checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
