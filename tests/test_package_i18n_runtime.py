#!/usr/bin/env python3
"""Native package i18n runtime: ctx.t/tp/locale/locales in a real browser.

Boots an isolated EthOS instance with one installed native package declaring
en/pl catalogs, opens its window with locale en then pl, and checks the rendered
DOM receives localized strings/plural forms and the locale metadata.
"""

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

DATA = Path(tempfile.mkdtemp(prefix="ethos-pkg-i18n-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "pkg-i18n-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))
from backend.routers.auth import _create_token  # noqa: E402
from backend.services import packages_store  # noqa: E402

MODULE = """
export async function render(container, ctx) {
    const box = document.createElement('div');
    box.id = 'native-i18n-status';
    box.dataset.locale = ctx.locale;
    box.dataset.locales = (ctx.locales || []).map((l) => l.code).join(',');
    box.textContent = [ctx.t('hello', { name: 'World' }), ctx.tp('files', 2), ctx.tp('files', 5)].join('|');
    container.appendChild(box);
}
"""

EN = {
    "hello": "Hello {name}",
    "files.one": "{count} file",
    "files.other": "{count} files",
}
PL = {
    "hello": "Witaj {name}",
    "files.one": "{count} plik",
    "files.few": "{count} pliki",
    "files.many": "{count} plików",
    "files.other": "{count} pliku",
}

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
        print("ETHOS_TEST_BASE is set — skipping self-spawned package i18n UI test")
        return 77
    try:
        from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
    except ImportError:
        print("playwright is not installed — skipping")
        return 77

    pkg_id = "native-i18n"
    pkg_dir = DATA / "packages" / "apps" / pkg_id
    (pkg_dir / "frontend" / "locales").mkdir(parents=True)
    (pkg_dir / "frontend" / "app.js").write_text(MODULE, encoding="utf-8")
    (pkg_dir / "frontend" / "locales" / "en.json").write_text(json.dumps(EN), encoding="utf-8")
    (pkg_dir / "frontend" / "locales" / "pl.json").write_text(json.dumps(PL), encoding="utf-8")
    packages_store.add_package(
        {
            "id": pkg_id,
            "name": "Native I18n",
            "version": "1.0.0",
            "icon": "N",
            "description": "Native i18n demo",
            "trust": "pinned",
            "ui": {"mode": "native", "entry": "frontend/app.js"},
            "i18n": {
                "default": "en",
                "metadata": {"pl": {"name": "Natywny i18n", "description": "Demo i18n"}},
                "catalogs": {
                    "en": "frontend/locales/en.json",
                    "pl": "frontend/locales/pl.json",
                },
            },
            "files": [
                {"path": "frontend/app.js", "url": "local", "sha256": "0" * 64, "mode": 420},
                {"path": "frontend/locales/en.json", "url": "local", "sha256": "0" * 64, "mode": 420},
                {"path": "frontend/locales/pl.json", "url": "local", "sha256": "0" * 64, "mode": 420},
            ],
        }
    )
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
                def open_package(locale: str):
                    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
                    page.goto(base, wait_until="domcontentloaded")
                    wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
                    page.evaluate(f"window.openApp('pkg-{pkg_id}')")
                    page.wait_for_selector("#native-i18n-status", timeout=15000)
                    info = {
                        "text": page.inner_text("#native-i18n-status"),
                        "locale": page.get_attribute("#native-i18n-status", "data-locale"),
                        "locales": page.get_attribute("#native-i18n-status", "data-locales"),
                    }
                    ctx.close()
                    return info, errors

                en, en_errors = open_package("en")
                check("native ctx.t interpolates en", en["text"].startswith("Hello World"), str(en))
                check("native ctx.tp uses en plurals", en["text"].endswith("2 files|5 files"), str(en))
                check("native ctx.locale is en", en["locale"] == "en", str(en))
                check("native ctx.locales lists en,pl", en["locales"] == "en,pl", str(en))
                check("native en render has no JS errors", not en_errors, "; ".join(en_errors))

                set_locale(base, token, "pl")
                pl, pl_errors = open_package("pl")
                check("native ctx.t interpolates pl", pl["text"].startswith("Witaj World"), str(pl))
                check("native ctx.tp uses pl few/many", pl["text"].endswith("2 pliki|5 plików"), str(pl))
                check("native ctx.locale is pl", pl["locale"] == "pl", str(pl))
                check("native pl render has no JS errors", not pl_errors, "; ".join(pl_errors))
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
    print("\nAll native package i18n runtime checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
