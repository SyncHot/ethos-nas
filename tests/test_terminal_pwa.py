#!/usr/bin/env python3
"""Terminal PWA E2E (Playwright) — issue #4, docs/terminal-pwa.md.

Boots an isolated EthOS instance and verifies the standalone page at /terminal:
public shell + manifest, the login gate, the admin-only card for non-admins,
the target picker fed by /api/terminal/options, a real PTY round-trip over
/ws/terminal/host, the OSC 52 clipboard path (in-pane copy → tmux
``set-clipboard on`` → browser tap → navigator.clipboard), and the shipped
completion.js marker parser inside the browser. Skipped when Playwright is
not installed.

    .venv/bin/python tests/test_terminal_pwa.py
"""

from __future__ import annotations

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
DATA = Path(tempfile.mkdtemp(prefix="ethos-term-pwa-"))
TMUX_SOCK = DATA / "tmux.sock"
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "term-pwa-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        # Isolated tmux server: the router then persists sessions through tmux
        # (the OSC 52 clipboard path under test) without touching the production
        # /run/ethos-terminal socket.
        "ETHOS_TMUX_SOCKET": str(TMUX_SOCK),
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


def http_get(url: str) -> tuple[int, str, dict]:
    request = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            ctype = response.headers.get("content-type", "")
            body = response.read()
            payload = json.loads(body) if "json" in ctype else {}
            return response.status, ctype, payload
    except urllib.error.HTTPError as exc:
        return exc.code, "", {}


def _check_osc52_clipboard(page, base: str) -> None:
    """The tmux set-clipboard fix, end to end in the browser.

    A program inside the pane emits ``ESC ] 52;c;<base64>``; tmux only
    re-emits it to the attached client when ``set-clipboard on`` (the router
    guarantees that per connection), and the frontend tap must land the
    decoded text in navigator.clipboard.
    """
    page.bring_to_front()
    page.click("#term-host")
    page.keyboard.type(r"printf '\033]52;c;aGVsbG8=\007'")
    page.keyboard.press("Enter")
    try:
        page.wait_for_function(
            "async () => (await navigator.clipboard.readText()) === 'hello'",
            timeout=15000,
        )
        check("OSC 52 copy reaches the browser clipboard", True)
    except Exception as exc:  # noqa: BLE001 — report, don't crash the run
        got = page.evaluate("() => navigator.clipboard.readText().catch(() => '<unreadable>')")
        check("OSC 52 copy reaches the browser clipboard", False, f"{exc}; clipboard={got!r}")

    # Server-side: the option the router guarantees must be in effect.
    tmux_bin = shutil.which("tmux")
    if tmux_bin and TMUX_SOCK.exists():
        opt = subprocess.run(
            [tmux_bin, "-S", str(TMUX_SOCK), "show-options", "-s", "set-clipboard"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        check(
            "tmux server runs with set-clipboard on",
            opt.returncode == 0 and "on" in opt.stdout,
            f"{opt.stdout!r} {opt.stderr!r}",
        )
    else:
        check("tmux server runs with set-clipboard on", True, "skipped — no tmux/socket")


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed — skipping")
        return 0

    port = free_port()
    env = {**os.environ, "ETHOS_PORT": str(port)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    admin_token = _create_token("term-pwa", "term-pwa", "admin")
    user_token = _create_token("term-user", "term-user", "user")

    try:
        # ── server up + public shell/manifest (no auth) ──────────────────────
        end = time.time() + 60
        while time.time() < end:
            try:
                urllib.request.urlopen(base + "/terminal", timeout=2)
                break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.3)
        if proc.poll() is not None:
            if proc.stderr is not None:
                print(proc.stderr.read()[-2000:], file=sys.stderr)
            check("isolated instance started", False)
            return 1

        status, ctype, _ = http_get(base + "/terminal")
        check("GET /terminal is public and serves HTML", status == 200 and "text/html" in ctype, f"{status} {ctype}")
        status, _, _ = http_get(base + "/terminal/")
        check("GET /terminal/ serves the same shell", status == 200, str(status))
        status, ctype, manifest = http_get(base + "/manifest-terminal.webmanifest")
        check(
            "GET /manifest-terminal.webmanifest is public JSON",
            status == 200 and "manifest" in ctype,
            f"{status} {ctype}",
        )
        check(
            "manifest is scoped to /terminal",
            manifest.get("scope") == "/terminal" and manifest.get("start_url") == "/terminal",
            json.dumps({k: manifest.get(k) for k in ("id", "start_url", "scope")}),
        )

        with sync_playwright() as p:
            browser = p.chromium.launch()

            # ── login gate (no token) ────────────────────────────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            page = context.new_page()
            page.goto(base + "/terminal")
            page.locator("#term-login").wait_for(state="visible", timeout=15000)
            check("anonymous visitor sees the login card", page.locator("#term-login").is_visible())
            check("anonymous visitor does not see the terminal", page.locator("#term-main").is_hidden())
            context.close()

            # ── non-admin → admin card (options answers 403) ─────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            page = context.new_page()
            page.goto(base + "/terminal")
            page.locator("#term-admin").wait_for(state="visible", timeout=15000)
            check("non-admin sees the admin-required card", page.locator("#term-admin").is_visible())
            check("non-admin never gets a terminal", page.locator("#term-main").is_hidden())
            context.close()

            # ── admin: picker, xterm, real PTY round-trip ────────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
            context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(admin_token)});")
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base + "/terminal")
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            check("admin sees the terminal", page.locator("#term-main").is_visible())

            options = page.evaluate("[...document.querySelectorAll('#term-target option')].map((o) => o.value)")
            check("target picker offers the host shell", "host" in options, json.dumps(options))
            check(
                "target picker defaults to host",
                page.evaluate("document.getElementById('term-target').value") == "host",
            )

            # Connected → the pill shows the target name.
            page.wait_for_function("document.getElementById('term-pill').textContent === 'host'", timeout=15000)
            check("WebSocket session connects", True)
            check("xterm mounted", page.locator("#term-host .xterm").count() > 0)

            # Round-trip: the echoed command line differs from the command's
            # output, so seeing the output proves bytes came back from the PTY.
            page.click("#term-host")
            page.keyboard.type("printf 'TERM_PWA_%s\\n' OK42")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('TERM_PWA_OK42')",
                timeout=15000,
            )
            check("PTY round-trip: command output renders in the terminal", True)

            _check_osc52_clipboard(page, base)

            # The shipped completion parser works inside the browser: feed it a
            # marker split across chunks, with an Enter recorded beforehand.
            alerts = page.evaluate("""async () => {
                const mod = await import('/static/terminal/completion.js');
                const seen = [];
                const watcher = mod.createCompletionWatcher({
                    thresholdMs: 10,
                    onDone: (info) => seen.push(info),
                });
                watcher.noteEnter();
                await new Promise((r) => setTimeout(r, 30));
                watcher.feed('output \\u001b]eth');
                watcher.feed('os-done;7\\u0007tail');
                // exit 130 (Ctrl+C) and sub-threshold runs never alert
                watcher.feed('\\u001b]ethos-done;130\\u0007');
                return seen;
            }""")
            check(
                "completion.js parses split OSC markers in the browser",
                len(alerts) == 1 and alerts[0].get("exitCode") == 7,
                json.dumps(alerts),
            )

            check("no page errors during the admin session", not errors, "; ".join(errors[:3]))
            context.close()

            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        # The isolated tmux server outlives uvicorn — tear it down with the test.
        tmux_bin = shutil.which("tmux")
        if tmux_bin and TMUX_SOCK.exists():
            subprocess.run(
                [tmux_bin, "-S", str(TMUX_SOCK), "kill-server"],
                capture_output=True,
                timeout=10,
                check=False,
            )

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
