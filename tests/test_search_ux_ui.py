#!/usr/bin/env python3
"""Universal Search request sequencing + busy state (#282) — real-UI regression.

Boots an isolated EthOS instance, opens the Search app and drives the real UI
with a gated `window.fetch` wrapper (deterministic, no timing races):

  • the Search button is disabled while a search is in flight (no double-submit),
  • a newer search aborts the previous fetch — the older response can never
    paint over the newer results,
  • type chips expose aria-pressed and re-run the search.

Requires Playwright. Skips when the browser runtime is missing.

Run:  .venv/bin/python tests/test_search_ux_ui.py
"""

import json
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
sys.path.insert(0, str(ROOT / "tests"))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

DATA = tempfile.mkdtemp(prefix="ethos-search-ux-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "search-ux-ui-test",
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


# Gates every /api/files/universal-search fetch in a held queue so the test
# decides when (and whether) each response lands — including the abort path.
FETCH_GATE_JS = """
window.__searchGate = { calls: [], pending: [] };
const origFetch = window.fetch.bind(window);
window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : ((input && input.url) || '');
    if (url.includes('/api/files/universal-search')) {
        window.__searchGate.calls.push(url);
        return new Promise((resolve, reject) => {
            const settle = (fn, arg) => { entry.settled = true; fn(arg); };
            const entry = { url, settled: false,
                resolve: (v) => settle(resolve, v),
                reject: (e) => settle(reject, e) };
            window.__searchGate.pending.push(entry);
            const signal = init && init.signal;
            if (signal) {
                if (signal.aborted) { entry.reject(new DOMException('Aborted', 'AbortError')); return; }
                signal.addEventListener('abort', () => entry.reject(new DOMException('Aborted', 'AbortError')), { once: true });
            }
        });
    }
    return origFetch(input, init);
};
"""


def search_payload(query: str, name: str) -> dict:
    return {
        "query": query,
        "total": 1,
        "truncated_any": False,
        "roots": [{"root": "/mnt/test", "count": 1, "truncated": False}],
        "skipped_roots": [],
        "results": [
            {
                "name": name,
                "path": f"/mnt/test/{name}",
                "is_dir": False,
                "size": 1234,
                "modified": 1700000000,
                "root": "/mnt/test",
            }
        ],
    }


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
            except Exception as exc:
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            context.add_init_script(FETCH_GATE_JS)
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base)
            wait_for_js(page, "typeof window.openApp === 'function'", timeout=20000)
            page.evaluate("window.openApp('search')")
            page.wait_for_selector('[data-testid="window-search"]', timeout=15000)
            page.wait_for_selector('[data-testid="us-query-input"]', timeout=10000)

            def pending_count() -> int:
                return page.evaluate("window.__searchGate.pending.filter((p) => !p.settled).length")

            def wait_pending(n: int, timeout_ms: int = 8000) -> bool:
                try:
                    wait_for_js(
                        page,
                        f"() => window.__searchGate.pending.filter((p) => !p.settled).length === {n}",
                        timeout=timeout_ms,
                    )
                    return True
                except AssertionError:
                    return False

            # ── Search 1 ("alpha") goes in flight; button must lock ──
            page.fill('[data-testid="us-query-input"]', "alpha")
            page.press('[data-testid="us-query-input"]', "Enter")
            check("first search request is issued", wait_pending(1))
            btn_disabled = page.evaluate("document.querySelector('#usGoBtn').disabled === true")
            check("Search button is disabled while a search runs (AC2)", btn_disabled)

            # ── Search 2 ("beta") supersedes: previous fetch is aborted ──
            page.fill('[data-testid="us-query-input"]', "beta")
            page.press('[data-testid="us-query-input"]', "Enter")
            # Two requests total; the first is aborted synchronously, so only
            # one stays unsettled — wait on the call count, not pending ones.
            try:
                wait_for_js(page, "() => window.__searchGate.pending.length === 2", timeout=8000)
                second_issued = True
            except AssertionError:
                second_issued = False
            check("second search request is issued", second_issued)
            first_aborted = page.evaluate("window.__searchGate.pending[0].settled === true")
            check("the superseded fetch is aborted, not left to land (AC1)", first_aborted)
            calls = page.evaluate("window.__searchGate.calls.length")
            check("no double-submit — exactly two requests issued", calls == 2, f"calls={calls}")

            # ── The newer response renders; the button unlocks ──
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => p.url.includes('q=beta'));
                    entry.resolve(new Response(JSON.stringify(%s), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
                % json.dumps(search_payload("beta", "beta-file.txt"))
            )
            try:
                wait_for_js(
                    page,
                    """() => {
                        const row = document.querySelector('[data-testid="us-result-row"]');
                        return !!row && row.textContent.includes('beta-file.txt');
                    }""",
                    timeout=8000,
                )
                beta_rendered = True
            except AssertionError:
                beta_rendered = False
            check("the newer search result renders (AC1)", beta_rendered)
            btn_enabled = page.evaluate("document.querySelector('#usGoBtn').disabled === false")
            check("Search button re-enables after the flight settles (AC2)", btn_enabled)

            # ── A late stale response must not repaint anything ──
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => p.url.includes('q=alpha'));
                    // Already rejected by the abort; resolve is a no-op — assert the UI kept beta.
                    entry.resolve(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
            )
            page.wait_for_timeout(400)
            still_beta = page.evaluate(
                """() => {
                    const row = document.querySelector('[data-testid="us-result-row"]');
                    return !!row && row.textContent.includes('beta-file.txt');
                }"""
            )
            check("a late stale response cannot overwrite newer results (AC1)", still_beta)

            # ── Type chip: aria-pressed + re-run (audit #63 observation) ──
            page.click('[data-testid="us-chip-images"]')
            check("chip click starts a new search", wait_pending(1))
            pressed = page.evaluate(
                "document.querySelector('[data-testid=\"us-chip-images\"]').getAttribute('aria-pressed') === 'true'"
            )
            check("active type chip exposes aria-pressed=true", pressed)
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => !p.settled);
                    entry.resolve(new Response(JSON.stringify({ query: 'beta', total: 0, roots: [], skipped_roots: [] }),
                        { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
            )
            try:
                wait_for_js(
                    page,
                    "() => document.querySelector('[data-testid=\"us-results\"]').textContent.includes('No files matching')",
                    timeout=8000,
                )
                empty_rendered = True
            except AssertionError:
                empty_rendered = False
            check("empty result set renders the empty state", empty_rendered)

            # ── #507: mtime range filter controls reach the request ──
            page.evaluate(
                """() => {
                    const from = document.querySelector('[data-testid="us-date-from"]');
                    const to = document.querySelector('[data-testid="us-date-to"]');
                    from.value = '2026-01-01';
                    to.value = '2026-12-25';
                    to.dispatchEvent(new Event('change', { bubbles: true }));
                }"""
            )
            check("date filter change re-runs the search", wait_pending(1))
            date_url = page.evaluate(
                "() => window.__searchGate.pending.find((p) => !p.settled).url"
            )
            check("request carries date_from/date_to (#507)",
                  "date_from=2026-01-01" in date_url and "date_to=2026-12-25" in date_url, date_url)
            truncated_payload = search_payload("beta", "page1.txt")
            truncated_payload["truncated_any"] = True
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => !p.settled);
                    entry.resolve(new Response(JSON.stringify(%s), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
                % json.dumps(truncated_payload)
            )
            try:
                wait_for_js(
                    page,
                    "() => document.querySelector('[data-testid=\"us-load-more\"]') !== null",
                    timeout=8000,
                )
                load_more_shown = True
            except AssertionError:
                load_more_shown = False
            check("truncated result set shows Load more (#507)", load_more_shown)

            # ── #507: Load more fetches the next page and appends it ──
            page.click('[data-testid="us-load-more"]')
            check("load-more issues the next page request", wait_pending(1))
            more_url = page.evaluate(
                "() => window.__searchGate.pending.find((p) => !p.settled).url"
            )
            check("load-more requests offset=100 (#507)", "offset=100" in more_url, more_url)
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => !p.settled);
                    entry.resolve(new Response(JSON.stringify(%s), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
                % json.dumps(search_payload("beta", "page2.txt"))
            )
            try:
                wait_for_js(
                    page,
                    "() => document.querySelectorAll('[data-testid=\"us-result-row\"]').length === 2",
                    timeout=8000,
                )
                appended = True
            except AssertionError:
                appended = False
            check("load-more appends the next page to the results (#507)", appended)

            # ── #281: Retry on the error card re-runs the search ──
            page.fill('[data-testid="us-query-input"]', "gamma")
            page.press('[data-testid="us-query-input"]', "Enter")
            check("failing search request is issued", wait_pending(1))
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => !p.settled);
                    entry.reject(new Error('HTTP 500 injected'));
                }"""
            )
            try:
                wait_for_js(
                    page,
                    """() => document.querySelector('[data-testid="us-results"] .ethos-error [data-state-action="retry"]') !== null""",
                    timeout=8000,
                )
                error_card = True
            except AssertionError:
                error_card = False
            check("error card with a Retry button renders on failure (#281)", error_card)
            calls_before_retry = page.evaluate("window.__searchGate.calls.length")
            page.click('[data-testid="us-results"] [data-state-action="retry"]')
            try:
                wait_for_js(
                    page,
                    f"() => window.__searchGate.calls.length === {calls_before_retry + 1}",
                    timeout=8000,
                )
                retry_issued = True
            except AssertionError:
                retry_issued = False
            check("Retry re-issues the search request (#281)", retry_issued)
            page.evaluate(
                """() => {
                    const entry = window.__searchGate.pending.find((p) => !p.settled);
                    entry.resolve(new Response(JSON.stringify({ query: 'gamma', total: 0, roots: [], skipped_roots: [] }),
                        { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }"""
            )
            try:
                wait_for_js(
                    page,
                    "() => !document.querySelector('[data-testid=\"us-results\"] .ethos-error')",
                    timeout=8000,
                )
                error_gone = True
            except AssertionError:
                error_gone = False
            check("error card disappears after a successful retry (#281)", error_gone)

            check("no JS errors during the run", not errors, "; ".join(errors[:3]))

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s): {', '.join(FAILURES)}")
        return 1
    print("All Search UX sequencing checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
