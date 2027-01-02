#!/usr/bin/env python3
"""Runtime i18n behaviour (en/pl) — real browser on an isolated EthOS instance.

Covers:
  • login overlay translates from the pre-login localStorage preference,
  • runtime t/tp/fallback/localizePackageField contracts,
  • Settings → Language switches to pl, persists /api/system/user-preferences
    and survives reload,
  • missing pl keys fall back to en (empty pl catalog fixture) and missing
    keys return the key,
  • catalogs are cached in localStorage for offline PWA startup.

Requires Playwright. Skips with exit code 77 when the browser runtime is
missing or when ETHOS_TEST_BASE points at a remote instance.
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
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-i18n-runtime-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "i18n-runtime-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from backend.routers.auth import _create_token  # noqa: E402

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


def _json_from_import(page, expression: str):
    return page.evaluate(f"async () => {{ {expression} }}")


def main() -> int:
    if os.environ.get("ETHOS_TEST_BASE"):
        print("ETHOS_TEST_BASE is set — skipping self-spawned i18n runtime UI test")
        return 77
    try:
        from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
    except ImportError:
        print("playwright is not installed — skipping")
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
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            return 1

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                # ── 1. Pre-login language from localStorage ─────────────────────
                login_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                login_page = login_ctx.new_page()
                login_errors = []
                login_page.on("pageerror", lambda exc: login_errors.append(str(exc)))
                login_page.add_init_script("localStorage.setItem('ethos.i18n.locale', 'pl');")
                login_page.goto(base, wait_until="domcontentloaded")
                wait_for_js(
                    login_page,
                    "document.getElementById('loginSubtitle') && document.getElementById('loginSubtitle').textContent.includes('Zaloguj')",
                    timeout=15000,
                )
                check("login subtitle translated to pl", "Zaloguj" in login_page.inner_text("#loginSubtitle"))
                check(
                    "login username placeholder translated to pl",
                    login_page.get_attribute("#loginUsername", "placeholder") == "Wpisz nazwę użytkownika",
                    str(login_page.get_attribute("#loginUsername", "placeholder")),
                )
                check("login has no JS errors", not login_errors, "; ".join(login_errors))
                login_ctx.close()

                # ── 1b. First-run wizard follows the pre-login locale ───────────
                wiz_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                wiz_page = wiz_ctx.new_page()
                wiz_errors = []
                wiz_page.on("pageerror", lambda exc: wiz_errors.append(str(exc)))
                wiz_page.route(
                    "**/api/setup/status",
                    lambda route: route.fulfill(status=200, content_type="application/json", body='{"required": true}'),
                )
                wiz_page.route(
                    "**/api/setup/wizard-state",
                    lambda route: route.fulfill(status=200, content_type="application/json", body='{"steps": {}}'),
                )
                wiz_page.add_init_script("localStorage.setItem('ethos.i18n.locale', 'pl');")
                wiz_page.goto(base, wait_until="domcontentloaded")
                wait_for_js(
                    wiz_page,
                    "document.getElementById('wizardTitle') && document.getElementById('wizardTitle').textContent === 'Język'",
                    timeout=15000,
                )
                check("wizard subtitle translated to pl", wiz_page.inner_text("#loginSubtitle") == "Kreator pierwszego uruchomienia", wiz_page.inner_text("#loginSubtitle"))
                check("wizard step title translated to pl", wiz_page.inner_text("#wizardTitle") == "Język", wiz_page.inner_text("#wizardTitle"))
                check("wizard progress translated to pl", wiz_page.inner_text("#wizardProgress") == "Krok 1 z 5", wiz_page.inner_text("#wizardProgress"))
                check("wizard language options come from index", wiz_page.eval_on_selector_all("#wLang option", "els => els.map(e => e.value)") == ["en", "pl"])
                check("wizard has no JS errors", not wiz_errors, "; ".join(wiz_errors))
                wiz_ctx.close()

                # ── 2. Authenticated runtime + Settings → Language ───────────────
                ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
                page.goto(base, wait_until="domcontentloaded")
                wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)

                state = _json_from_import(page, """
                    const i18n = await import('/static/core/i18n.js');
                    const reg = await import('/static/core/registry.js');
                    return {
                        locale: i18n.getLocale(),
                        docLang: document.documentElement.lang,
                        title: reg.getRegistry().overview.title,
                        tp1: i18n.tp('common.items', 1),
                        tp5: i18n.tp('common.items', 5),
                        pkgFallback: i18n.localizePackageField({ name: 'Photos', i18n: { metadata: { pl: { name: 'Zdjęcia' } } } }, 'name'),
                        missing: i18n.t('missing.key.for.test'),
                        hasEnCache: Boolean(localStorage.getItem('ethos.i18n.catalog.en')),
                    };
                """)
                check("default locale is en", state["locale"] == "en", str(state["locale"]))
                check("document lang is en", state["docLang"] == "en", str(state["docLang"]))
                check("registry title is translated en", state["title"] == "System Overview", str(state["title"]))
                check("tp en singular", state["tp1"] == "1 item", str(state["tp1"]))
                check("tp en plural", state["tp5"] == "5 items", str(state["tp5"]))
                check("package field falls back to canonical name in en", state["pkgFallback"] == "Photos", str(state["pkgFallback"]))
                check("missing key returns key", state["missing"] == "missing.key.for.test", str(state["missing"]))
                check("active catalog cached in localStorage", state["hasEnCache"], str(state))

                page.evaluate("window.openApp('settings')")
                page.wait_for_selector('[data-testid="settings-shell"]', timeout=15000)
                page.click('[data-testid="settings-nav-language"]')
                page.wait_for_selector('[data-testid="settings-language-panel"]', timeout=15000)
                check("Settings → Language is its own section", page.locator('[data-testid="settings-language-panel"]').count() == 1)
                options = page.eval_on_selector_all(
                    '[data-testid="settings-lang-select"] option', "els => els.map(e => e.value)"
                )
                check("language options come from index.json", options == ["en", "pl"], str(options))

                page.select_option('[data-testid="settings-lang-select"]', "pl")
                wait_for_js(
                    page,
                    "document.documentElement.lang === 'pl' && typeof window.openApp === 'function'",
                    timeout=25000,
                )
                pl_state = _json_from_import(page, """
                    const i18n = await import('/static/core/i18n.js');
                    const reg = await import('/static/core/registry.js');
                    const prefs = await fetch('/api/system/user-preferences', {
                        headers: { Authorization: 'Bearer ' + localStorage.getItem('token') },
                    }).then((r) => r.json());
                    return {
                        locale: i18n.getLocale(),
                        prefs: prefs.locale,
                        hasPlCache: Boolean(localStorage.getItem('ethos.i18n.catalog.pl')),
                        docLang: document.documentElement.lang,
                        title: reg.getRegistry().overview.title,
                        tp2: i18n.tp('common.items', 2),
                        tp5: i18n.tp('common.items', 5),
                        pkgPl: i18n.localizePackageField({ name: 'Photos', i18n: { metadata: { pl: { name: 'Zdjęcia' } } } }, 'name'),
                    };
                """)
                check("language switch persisted on server", pl_state["prefs"] == "pl", str(pl_state))
                check("new catalog cached in localStorage", pl_state.get("hasPlCache") is True, str(pl_state))
                check("language switch survives reload", pl_state["locale"] == "pl", str(pl_state["locale"]))
                check("document lang updates to pl", pl_state["docLang"] == "pl", str(pl_state["docLang"]))
                check("registry title translated to pl", pl_state["title"] == "Przegląd systemu", str(pl_state["title"]))
                check("tp pl few form", pl_state["tp2"] == "2 elementy", str(pl_state["tp2"]))
                check("tp pl many form", pl_state["tp5"] == "5 elementów", str(pl_state["tp5"]))
                check("package field localized to pl", pl_state["pkgPl"] == "Zdjęcia", str(pl_state["pkgPl"]))
                check("authenticated flow has no JS errors", not errors, "; ".join(errors))
                ctx.close()

                # ── 3. pl catalog missing keys falls back to en ──────────────────
                fb_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                fb_page = fb_ctx.new_page()
                fb_page.route(
                    "**/static/locales/pl.json",
                    lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
                )
                fb_page.add_init_script(
                    f"localStorage.setItem('token', {json.dumps(token)});"
                    " localStorage.setItem('ethos.i18n.locale', 'pl');"
                )
                fb_page.goto(base, wait_until="domcontentloaded")
                wait_for_js(fb_page, "typeof window.openApp === 'function'", timeout=20000)
                fb = _json_from_import(fb_page, """
                    const i18n = await import('/static/core/i18n.js');
                    const reg = await import('/static/core/registry.js');
                    return {
                        locale: i18n.getLocale(),
                        title: reg.getRegistry().overview.title,
                        tp5: i18n.tp('common.items', 5),
                        missing: i18n.t('missing.key.for.test'),
                    };
                """)
                check("fallback locale stays selected", fb["locale"] == "pl", str(fb["locale"]))
                check("missing pl key falls back to en", fb["title"] == "System Overview", str(fb["title"]))
                check("missing pl plural falls back to en", fb["tp5"] == "5 items", str(fb["tp5"]))
                check("missing key in both catalogs returns key", fb["missing"] == "missing.key.for.test", str(fb["missing"]))
                fb_ctx.close()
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
    print("\nAll i18n runtime checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
