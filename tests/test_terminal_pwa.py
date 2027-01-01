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
from ui_wait import wait_for_js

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
    page.click(".term-pane:not([hidden])")
    page.keyboard.type(r"printf '\033]52;c;aGVsbG8=\007'")
    page.keyboard.press("Enter")
    try:
        wait_for_js(page, "async () => (await navigator.clipboard.readText()) === 'hello'", timeout=15000)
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

            # #270 — WCAG 2.5.5 hit-area guard (pattern: #267 videos / #269 notes).
            # #742 (owner, 2026-12-28): every control shrank ~60 % (44 px → 18 px),
            # so the floor moved to 18 px — it still guards against collapsed or
            # zero-size targets. Every visible button/input/select on the phone
            # surfaces must expose a ≥18 px bounding box, with no horizontal document
            # scroll. xterm internals
            # are excluded: the helper textarea is an offscreen key-capture proxy
            # (opacity 0), not a touch target — same documented-exception idea as the
            # videos player overlay.
            def measure_targets(pg):
                return pg.evaluate(
                    """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('button, input, select')) {
                        if (el.closest('.xterm')) continue; /* emulator internals */
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        out.push({
                            id: el.id || String(el.className).slice(0, 24) || el.tagName,
                            w: Math.round(r.width * 10) / 10,
                            h: Math.round(r.height * 10) / 10,
                        });
                    }
                    return {
                        targets: out,
                        scrollW: document.documentElement.scrollWidth,
                        innerW: window.innerWidth,
                    };
                }"""
                )

            def bad_targets(res):
                return [t for t in res["targets"] if t["h"] < 17.5 or t["w"] < 17.5]

            # ── login gate (no token) ────────────────────────────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            page = context.new_page()
            page.goto(base + "/terminal")
            page.locator("#term-login").wait_for(state="visible", timeout=15000)
            check("anonymous visitor sees the login card", page.locator("#term-login").is_visible())
            check("anonymous visitor does not see the terminal", page.locator("#term-main").is_hidden())
            # #270/#742 — login surface: fields + submit + topbar menu button ≥18 px.
            res = measure_targets(page)
            check(
                "login targets ≥18 px",
                bool(res["targets"]) and not bad_targets(res),
                str(bad_targets(res))[:600],
            )
            check(
                "no horizontal scroll (login)",
                res["scrollW"] <= res["innerW"] + 1,
                f"scrollWidth={res['scrollW']} innerWidth={res['innerW']}",
            )
            context.close()

            # ── non-admin → admin card (options answers 403) ─────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(user_token)});")
            page = context.new_page()
            page.goto(base + "/terminal")
            page.locator("#term-admin").wait_for(state="visible", timeout=15000)
            check("non-admin sees the admin-required card", page.locator("#term-admin").is_visible())
            check("non-admin never gets a terminal", page.locator("#term-main").is_hidden())
            context.close()

            # ── admin: picker, xterm, real PTY round-trip ────────────────────
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            # #594 — transparent WebSocket wrapper: log every sent frame so the
            # key-bar repeat checks can count sends directly. Rendered-text counts
            # are unreliable here because the tty runs in canonical mode and only
            # flushes its line buffer on Enter; send() fires on every repeat tick.
            context.add_init_script(
                """
                window.__sentLog = [];
                const OrigWS = window.WebSocket;
                class TrackedWS extends OrigWS {
                    send(data) {
                        try {
                            if (data instanceof ArrayBuffer) {
                                window.__sentLog.push(new TextDecoder().decode(new Uint8Array(data)));
                            } else if (ArrayBuffer.isView(data)) {
                                window.__sentLog.push(
                                    new TextDecoder().decode(
                                        new Uint8Array(data.buffer, data.byteOffset, data.byteLength)));
                            }
                        } catch { /* logging must never break the socket */ }
                        return super.send(data);
                    }
                }
                window.WebSocket = TrackedWS;
                """
            )
            context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(admin_token)});")
            # #598 — stub navigator.vibrate so haptics checks can count ticks even
            # though headless Chromium may not expose the Vibration API at all.
            context.add_init_script(
                """
                window.__vibeCount = 0;
                Object.defineProperty(navigator, 'vibrate', {
                    value: () => { window.__vibeCount++; return true; },
                    configurable: true,
                });
                """
            )
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            page.goto(base + "/terminal?target=host")
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            check("admin sees the terminal", page.locator("#term-main").is_visible())

            check("target dropdown is gone", page.locator("#term-target").count() == 0)
            check("tab bar is rendered", page.locator("#term-tabs").is_visible())
            check("one tab exists for the session", page.locator("#term-tab-list .term-tab").count() == 1)

            # #270 — main surface (tabs with ×/＋ close/add + topbar) in both themes.
            for theme in ("light", "dark"):
                page.evaluate("(t) => { document.documentElement.className = t; }", theme)
                res = measure_targets(page)
                check(
                    f"main touch targets ≥18 px ({theme})",
                    bool(res["targets"]) and not bad_targets(res),
                    str(bad_targets(res))[:600],
                )
                check(
                    f"no horizontal scroll (main, {theme})",
                    res["scrollW"] <= res["innerW"] + 1,
                    f"scrollWidth={res['scrollW']} innerWidth={res['innerW']}",
                )
            page.evaluate("() => { document.documentElement.className = 'light'; }")
            # #270/#742 — menu surface: items + the command-alerts select ≥18 px.
            page.click("#term-menu-btn")
            page.wait_for_selector("#term-menu:not([hidden])", timeout=5000)
            res = measure_targets(page)
            check("menu items ≥18 px", not bad_targets(res), str(bad_targets(res))[:600])
            page.click("#term-menu-btn")
            page.wait_for_selector("#term-menu[hidden]", state="attached", timeout=5000)

            # Connected → the pill shows the login name.
            wait_for_js(page, "document.getElementById('term-pill').textContent === 'host'", timeout=15000)
            check("WebSocket session connects", True)
            check("xterm mounted", page.locator("#term-panes .xterm").count() > 0)

            # Mobile key bar presence & tap targets
            check("key bar exists on mobile", page.locator("#term-keybar").count() > 0)
            # #594 — has_touch makes headless Chromium report pointer:coarse, so
            # initKeyBar unhides the bar and the pointer:fine CSS rule does not
            # apply: it must be visible natively, with no style forcing.
            coarse = page.evaluate("() => window.matchMedia('(pointer: coarse)').matches")
            keybar_unhidden = page.evaluate(
                "() => { const el = document.getElementById('term-keybar'); return !!el && !el.hidden; }"
            )
            check(
                "key bar is natively visible on a touch device (pointer: coarse)",
                coarse and keybar_unhidden,
                f"coarse={coarse} hidden={not keybar_unhidden}",
            )
            if not keybar_unhidden:
                # Environment fallback (headless without a coarse pointer): force
                # the bar visible so the geometry/behaviour checks below still run.
                page.evaluate("""() => {
                    const el = document.querySelector('#term-keybar');
                    if (el) {
                        el.removeAttribute('hidden');
                        el.style.setProperty('display', 'flex', 'important');
                        el.style.setProperty('visibility', 'visible', 'important');
                    }
                }""")
            # #598/#596 — the Fn page adds a key to group 1 and three hidden F
            # groups; geometry checks count the *visible* keys (19 by default:
            # 13 + the six special-character keys of #596).
            keybar_boxes = [btn.bounding_box() for btn in page.locator("#term-keybar .term-key:visible").all()]
            check(
                "key bar tap targets ≥18 px",
                len(keybar_boxes) == 19 and all(b and b["width"] >= 17.5 and b["height"] >= 17.5 for b in keybar_boxes),
                f"boxes={keybar_boxes}",
            )
            # #594 — 12 keys + group gaps must fit a 390 px phone without a
            # horizontal document scroll (column-flex bar, flex-grow keys).
            res = measure_targets(page)
            check(
                "no horizontal scroll (key bar visible, 390 px)",
                res["scrollW"] <= res["innerW"] + 1,
                f"scrollWidth={res['scrollW']} innerWidth={res['innerW']}",
            )

            # #593/#598/#596 — Termius-style structure: four visible groups by
            # default (modifiers+basics carries five keys with Fn, plus the
            # special-characters row of #596), plus three hidden F-key pages
            # revealed by the Fn toggle.
            check("key bar has 4 visible key groups", page.locator("#term-keybar .term-keygroup:visible").count() == 4)
            check("key bar has 19 visible keys", page.locator("#term-keybar .term-key:visible").count() == 19)
            check(
                "key bar has 12 hidden F-keys in 3 pages",
                page.locator("#term-keybar .term-fgroup").count() == 3
                and page.locator("#term-keybar .term-fgroup .term-key").count() == 12,
            )
            check(
                "key bar has sticky Ctrl/Alt toggles",
                page.locator('#term-keybar .term-key-mod[data-mod="ctrl"]').count() == 1
                and page.locator('#term-keybar .term-key-mod[data-mod="alt"]').count() == 1,
            )
            check(
                "all four arrows are hold-to-repeat", page.locator("#term-keybar .term-key[data-repeat]").count() == 4
            )
            for name in ("Esc", "Tab", "Home", "End", "PgUp", "PgDn"):
                check(f"key bar has {name} key", page.locator("#term-keybar .term-key", has_text=name).count() == 1)

            # #596 — special-characters row: one group with exactly the six keys
            # / | ~ - _ . (Termux extra-keys style), each ≥18 px via the box check.
            check(
                "key bar has a special-characters row (#596)",
                page.locator("#term-keybar .term-cgroup").count() == 1
                and page.locator("#term-keybar .term-cgroup .term-key").count() == 6,
            )
            for ch in ("/", "|", "~", "-", "_", "."):
                check(
                    f"character row has a {ch!r} key",
                    page.locator(f'#term-keybar .term-cgroup .term-key[data-char="{ch}"]').count() == 1,
                )

            # #594 — long-press must not pop the context menu on any key.
            ctx_prevented = page.evaluate(
                """() => {
                    const btn = document.querySelector('#term-keybar .term-key');
                    const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
                    btn.dispatchEvent(ev);
                    return ev.defaultPrevented;
                }"""
            )
            check("long-press context menu is suppressed on the key bar", ctx_prevented)

            # ── #598 — Fn page (F1–F12), repeat-speed setting, haptic feedback ──
            # Count WebSocket frames whose decoded bytes equal a marker (e.g. the
            # Up-arrow sequence "\x1b[A") — see the TrackedWS wrapper above.
            def count_sent(marker: str) -> int:
                return page.evaluate(
                    "() => (window.__sentLog || []).filter((s) => s === %s).length" % json.dumps(marker)
                )

            fn_btn = page.locator("#term-keybar .term-key-fn")
            check(
                "key bar has an Fn toggle (disarmed by default)",
                fn_btn.count() == 1 and fn_btn.get_attribute("aria-pressed") == "false",
            )

            def open_menu():
                page.click("#term-menu-btn")
                page.wait_for_selector("#term-menu:not([hidden])", timeout=5000)

            def close_menu():
                page.click("#term-menu-btn")
                page.wait_for_selector("#term-menu[hidden]", state="attached", timeout=5000)

            open_menu()
            check(
                "menu defaults: repeat=normal, haptics=off",
                page.locator("#term-repeat").input_value() == "normal"
                and page.locator("#term-haptics").input_value() == "off",
            )
            close_menu()

            # Haptics: off by default → an explicit Ctrl tap produces no tick…
            ctrl_btn = page.locator('#term-keybar .term-key-mod[data-mod="ctrl"]')
            v0 = page.evaluate("() => window.__vibeCount || 0")
            ctrl_btn.click()
            v1 = page.evaluate("() => window.__vibeCount || 0")
            check("haptics off by default: Ctrl tap does not vibrate", v1 == v0, f"before={v0} after={v1}")

            # …enabled → every explicit arm/disarm tap ticks once.
            open_menu()
            page.select_option("#term-haptics", "on")
            close_menu()
            ctrl_btn.click()  # disarm again — the sticky state must not leak later
            v2 = page.evaluate("() => window.__vibeCount || 0")
            check("haptics on: Ctrl tap vibrates (≥1 tick)", v2 > v1, f"before={v1} after={v2}")
            check("Ctrl disarmed after the haptics taps", ctrl_btn.get_attribute("aria-pressed") == "false")

            # Repeat speed: slow → a ~500 ms hold sends exactly once (the 700 ms
            # delay is never reached). Right arrow on an empty prompt is a no-op
            # in readline, so the frame log is the only observable — and enough.
            open_menu()
            page.select_option("#term-repeat", "slow")
            close_menu()
            right_btn = page.locator('#term-keybar .term-key[data-dir="right"]')
            rbox = right_btn.bounding_box()
            assert rbox, "Right arrow has no bounding box"

            def hold_right(ms: int) -> None:
                page.mouse.move(rbox["x"] + rbox["width"] / 2, rbox["y"] + rbox["height"] / 2)
                page.mouse.down()
                page.wait_for_timeout(ms)
                page.mouse.up()

            r0 = count_sent("\x1b[C")
            hold_right(500)
            r1 = count_sent("\x1b[C")
            check("slow repeat: ~500 ms hold sends exactly once", r1 - r0 == 1, f"sent={r1 - r0}")

            # fast → a 600 ms hold repeats at least three times (280 ms delay +
            # 50 ms interval ⇒ ~7 frames; ≥3 keeps the check load-tolerant).
            open_menu()
            page.select_option("#term-repeat", "fast")
            close_menu()
            r2 = count_sent("\x1b[C")
            hold_right(600)
            r3 = count_sent("\x1b[C")
            check("fast repeat: 600 ms hold sends ≥3 frames", r3 - r2 >= 3, f"sent={r3 - r2}")

            # The settings survive a reload and the selects reflect them.
            page.reload()
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            wait_for_js(page, "() => document.getElementById('term-pill').textContent === 'host'", timeout=15000)
            check(
                "repeat speed + haptics persist across reload",
                page.locator("#term-repeat").input_value() == "fast"
                and page.locator("#term-haptics").input_value() == "on",
            )
            # Back to defaults for the remaining checks.
            open_menu()
            page.select_option("#term-repeat", "normal")
            page.select_option("#term-haptics", "off")
            close_menu()

            # Fn arms the F-key page: three F groups visible, arrows/nav hidden,
            # no horizontal scroll at 390 px; tapping an F key sends the raw
            # xterm sequence and returns to the normal page.
            fn_btn.click()
            check(
                "Fn arms the F-key page (aria-pressed, groups swapped)",
                fn_btn.get_attribute("aria-pressed") == "true"
                and page.locator("#term-keybar .term-fgroup:visible").count() == 3
                and page.locator('#term-keybar .term-key[data-dir="up"]:visible').count() == 0
                # #596 — the character row hides with arrows/nav while the F page is up.
                and page.locator("#term-keybar .term-cgroup:visible").count() == 0,
            )
            res = measure_targets(page)
            check(
                "no horizontal scroll with Fn armed (390 px)",
                res["scrollW"] <= res["innerW"] + 1,
                f"scrollWidth={res['scrollW']} innerWidth={res['innerW']}",
            )
            for label, seq in (("F1", "\x1bOP"), ("F5", "\x1b[15~"), ("F12", "\x1b[24~")):
                if fn_btn.get_attribute("aria-pressed") != "true":
                    fn_btn.click()  # each F-key tap returned to the normal page
                check(f"Fn page shows {label}", page.locator("#term-keybar .term-fgroup:visible").count() == 3)
                f0 = count_sent(seq)
                # Exact aria-label selector — has_text="F1" would also match F10.
                page.locator(f'#term-keybar .term-fgroup .term-key[aria-label="{label}"]').click()
                check(f"{label} tap sends {seq!r}", count_sent(seq) > f0)
                check(
                    f"{label} tap returns to the normal page",
                    fn_btn.get_attribute("aria-pressed") == "false"
                    and page.locator('#term-keybar .term-key[data-dir="up"]:visible').count() == 1,
                )
            # Re-tapping Fn alone also disarms the page.
            fn_btn.click()
            fn_btn.click()
            check(
                "re-tapping Fn disarms the F-key page",
                fn_btn.get_attribute("aria-pressed") == "false"
                and page.locator("#term-keybar .term-fgroup:visible").count() == 0
                and page.locator('#term-keybar .term-key[data-dir="up"]:visible').count() == 1,
            )

            # ── #596 — special-characters row behaviour: plain bytes via the
            # data-seq path, sticky Ctrl/Alt remapped exactly like soft-keyboard
            # characters. Counted through the TrackedWS frame log; the taps leave
            # characters on the readline line, so clear it (Ctrl+U) at the end.
            slash_btn = page.locator('#term-keybar .term-cgroup .term-key[data-char="/"]')
            s0 = count_sent("/")
            slash_btn.click()
            check("character row: / tap sends '/'", count_sent("/") > s0)

            alt_btn2 = page.locator('#term-keybar .term-key-mod[data-mod="alt"]')
            alt_btn2.click()  # arm Alt
            a0 = count_sent("\x1b/")
            slash_btn.click()
            check("sticky Alt+/ sends \\x1b/ (meta prefix)", count_sent("\x1b/") > a0)
            check("Alt disarms after the character key", alt_btn2.get_attribute("aria-pressed") == "false")

            ctrl_btn2 = page.locator('#term-keybar .term-key-mod[data-mod="ctrl"]')
            ctrl_btn2.click()  # arm Ctrl
            u0 = count_sent("\x1f")
            page.locator('#term-keybar .term-cgroup .term-key[data-char="_"]').click()
            check("sticky Ctrl+_ sends \\x1f", count_sent("\x1f") > u0)
            ctrl_btn2.click()  # re-arm — the _ tap consumed the first arming
            c0 = count_sent("/")
            slash_btn.click()  # Ctrl+/ has no control mapping → raw '/' + disarm
            check(
                "sticky Ctrl+/ (no ctrl-char map) sends raw '/' and disarms",
                count_sent("/") > c0 and ctrl_btn2.get_attribute("aria-pressed") == "false",
            )
            page.keyboard.press("Control+U")  # clear the readline line left by the taps

            # ── #597 — customizable key bar: menu entry, layout editor,
            # persistence across reloads, schema-validated fallback. The layout
            # lives in one global localStorage key; the bar is a single element
            # shared by all tabs (no per-tab state to drift).
            def keybar_dom_order():
                return page.evaluate(
                    "() => [...document.querySelectorAll('#term-keybar .term-keygroup[data-keygroup]')]"
                    ".map((g) => g.dataset.keygroup)"
                )

            check(
                "menu has a Customize key bar entry",
                page.locator("#term-keybar-customize").count() == 1,
            )
            # #734 — the editor must not contribute layout until it is opened:
            # .term-keybar-edit's display:flex once beat the UA [hidden] rule,
            # leaving ~280 px of phantom "extra keyboard" on every touch device.
            check(
                "layout editor is hidden until opened (#734)",
                not page.locator("#term-keybar-edit").is_visible(),
            )
            open_menu()
            check(
                "Customize entry is visible on a touch device",
                page.locator("#term-keybar-customize").is_visible(),
            )
            page.click("#term-keybar-customize")
            page.wait_for_selector("#term-keybar-edit:not([hidden])", timeout=5000)
            check(
                "editor opens with four group rows",
                page.locator("#term-kb-edit-rows .term-kb-edit-row").count() == 4,
            )
            labels = page.locator("#term-kb-edit-rows .term-kb-edit-label").all_text_contents()
            check(
                "default editor order: mod, arrows, nav, chars",
                labels == ["Modifiers & basics", "Arrows", "Navigation", "Special characters"],
                str(labels),
            )
            res = measure_targets(page)
            check(
                "editor: no horizontal scroll (390 px)",
                res["scrollW"] <= res["innerW"] + 1,
                f"scrollWidth={res['scrollW']} innerWidth={res['innerW']}",
            )
            check("editor targets ≥18 px", not bad_targets(res), str(bad_targets(res))[:300])

            # Keyboard path: focus "Move Navigation up" and press Enter (no
            # pointer involved) — the order must change exactly like a click.
            page.locator('#term-kb-edit-rows button[aria-label="Move Navigation up"]').focus()
            page.keyboard.press("Enter")
            stored = page.evaluate("() => JSON.parse(localStorage.getItem('ethos-terminal-pwa-keybar-layout'))")
            check(
                "keyboard Enter on Move-up reorders (nav above arrows)",
                stored == {"v": 1, "order": ["mod", "nav", "arrows", "chars"], "hidden": []},
                str(stored),
            )
            check(
                "bar DOM follows the stored order",
                keybar_dom_order() == ["mod", "nav", "arrows", "chars"],
                str(keybar_dom_order()),
            )

            # Hide the character row → the bar loses it, the editor marks it.
            page.locator('#term-kb-edit-rows button[aria-label="Hide Special characters"]').click()
            check(
                "hiding a group removes it from the live bar",
                page.locator("#term-keybar .term-cgroup:visible").count() == 0,
            )
            stored = page.evaluate("() => JSON.parse(localStorage.getItem('ethos-terminal-pwa-keybar-layout'))")
            check(
                "hide persists to localStorage",
                stored == {"v": 1, "order": ["mod", "nav", "arrows", "chars"], "hidden": ["chars"]},
                str(stored),
            )

            # Reload → order + hidden state survive; the editor reflects them.
            page.reload()
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            wait_for_js(page, "() => document.getElementById('term-pill').textContent === 'host'", timeout=15000)
            check(
                "reorder + hide survive a reload",
                keybar_dom_order() == ["mod", "nav", "arrows", "chars"]
                and page.locator("#term-keybar .term-cgroup:visible").count() == 0,
                str(keybar_dom_order()),
            )
            open_menu()
            page.click("#term-keybar-customize")
            page.wait_for_selector("#term-keybar-edit:not([hidden])", timeout=5000)
            labels = page.locator("#term-kb-edit-rows .term-kb-edit-label").all_text_contents()
            check(
                "editor shows the stored order and the hidden marker",
                labels[1] == "Navigation" and labels[3] == "Special characters — hidden",
                str(labels),
            )

            # Escape closes editor with focus return (#746)
            page.keyboard.press("Escape")
            page.wait_for_selector("#term-keybar-edit[hidden]", state="attached", timeout=5000)
            check(
                "Escape closes editor (computed display none)",
                not page.locator("#term-keybar-edit").is_visible(),
            )
            active_id = page.evaluate("() => document.activeElement.id")
            check(
                "Escape returns focus to Customize button",
                active_id == "term-keybar-customize",
                f"activeElement.id={active_id}",
            )

            # Reopen editor for reset
            open_menu()
            page.click("#term-keybar-customize")
            page.wait_for_selector("#term-keybar-edit:not([hidden])", timeout=5000)

            # Reset to defaults → historic layout, everything visible again.
            page.click("#term-kb-reset")
            page.click("#term-kb-done")
            page.wait_for_selector("#term-keybar-edit[hidden]", state="attached", timeout=5000)
            # #734 — [hidden] must actually hide the panel (computed display),
            # not merely carry the attribute: Done used to look dead on phones
            # and the stuck editor squeezed the terminal pane flat.
            check(
                "Done really hides the editor (#734)",
                not page.locator("#term-keybar-edit").is_visible(),
            )
            check(
                "reset restores the default layout (4 visible groups, DOM order)",
                keybar_dom_order() == ["mod", "arrows", "nav", "chars"]
                and page.locator("#term-keybar .term-keygroup:visible").count() == 4,
                str(keybar_dom_order()),
            )

            # Corrupt storage must never brick the bar: invalid JSON and a
            # schema-valid JSON with unknown ids both fall back to defaults.
            for bad in ("not json {{{", '{"v":1,"order":["bogus"],"hidden":[]}'):
                page.evaluate("(v) => localStorage.setItem('ethos-terminal-pwa-keybar-layout', v)", bad)
                page.reload()
                page.locator("#term-main").wait_for(state="visible", timeout=15000)
                wait_for_js(page, "() => document.getElementById('term-pill').textContent === 'host'", timeout=15000)
                check(
                    f"corrupt layout ({bad[:18]}…) falls back to defaults",
                    keybar_dom_order() == ["mod", "arrows", "nav", "chars"]
                    and page.locator("#term-keybar .term-keygroup:visible").count() == 4,
                    str(keybar_dom_order()),
                )
            # Leave a clean slate for the checks that follow.
            page.evaluate("() => localStorage.removeItem('ethos-terminal-pwa-keybar-layout')")

            # ── #595 — gesture layer: long-press + drag steering on arrows and
            # double-tap on the bar background = Tab. Touch via CDP (the capture
            # path, like #594); frame counts through TrackedWS.
            up_box = page.locator('#term-keybar .term-key[data-dir="up"]').bounding_box()
            right_box = page.locator('#term-keybar .term-key[data-dir="right"]').bounding_box()
            kb_box = page.locator("#term-keybar").bounding_box()
            assert up_box and right_box and kb_box
            cdp595 = context.new_cdp_session(page)

            def touch595(kind, x, y):
                pts = [] if kind == "touchEnd" else [{"x": x, "y": y}]
                cdp595.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})

            up_cx = up_box["x"] + up_box["width"] / 2
            up_cy = up_box["y"] + up_box["height"] / 2
            right_cx = right_box["x"] + right_box["width"] / 2
            right_cy = right_box["y"] + right_box["height"] / 2

            # Hold Up: it repeats on its own (past the 450 ms delay).
            u0 = count_sent("\x1b[A")
            touch595("touchStart", up_cx, up_cy)
            page.wait_for_timeout(750)
            u1 = count_sent("\x1b[A")
            check("hold Up auto-repeats before steering", u1 > u0, f"{u0}->{u1}")

            # Slide onto Right: the stream switches direction, Up goes quiet.
            r0 = count_sent("\x1b[C")
            touch595("touchMove", right_cx, right_cy)
            page.wait_for_timeout(250)
            r1 = count_sent("\x1b[C")
            check("sliding onto Right steers the stream", r1 > r0, f"{r0}->{r1}")
            u2 = count_sent("\x1b[A")
            page.wait_for_timeout(400)
            u3 = count_sent("\x1b[A")
            check("the old direction stops after steering", u3 == u2, f"{u2}->{u3}")
            r2 = count_sent("\x1b[C")
            page.wait_for_timeout(300)
            r3 = count_sent("\x1b[C")
            check("steered Right keeps repeating", r3 > r2, f"{r2}->{r3}")

            # Steer back onto Up: the stream follows the finger.
            touch595("touchMove", up_cx, up_cy)
            page.wait_for_timeout(250)
            u4 = count_sent("\x1b[A")
            check("steering back onto Up resumes it", u4 > u3, f"{u3}->{u4}")

            # Release stops everything (same stop path as #594).
            touch595("touchEnd", 0, 0)
            page.wait_for_timeout(350)
            u5 = count_sent("\x1b[A")
            r4 = count_sent("\x1b[C")
            page.wait_for_timeout(350)
            check("release stops the steered stream", count_sent("\x1b[A") == u5 and count_sent("\x1b[C") == r4)
            cdp595.detach()

            # ── #738 — scrub anchor ←/→ on background hold + slide ─────────────
            cdp738 = context.new_cdp_session(page)

            def touch738(kind, x, y):
                pts = [] if kind == "touchEnd" else [{"x": x, "y": y}]
                cdp738.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})

            # background point (left side of keybar)
            bg_x = kb_box["x"] + 20
            bg_y = kb_box["y"] + kb_box["height"] / 2
            # slide to right
            l0 = count_sent("\x1b[D")
            r0 = count_sent("\x1b[C")
            touch738("touchStart", bg_x, bg_y)
            page.wait_for_timeout(150)
            # move finger to right side
            touch738("touchMove", kb_box["x"] + kb_box["width"] - 20, bg_y)
            page.wait_for_timeout(500)
            r1 = count_sent("\x1b[C")
            check("scrub anchor right slide starts auto-repeat →", r1 > r0, f"{r0}->{r1}")
            # slide to left
            touch738("touchMove", kb_box["x"] + 20, bg_y)
            page.wait_for_timeout(500)
            l1 = count_sent("\x1b[D")
            check("scrub anchor left slide starts auto-repeat ←", l1 > l0, f"{l0}->{l1}")
            # ensure right stopped after switch
            r2 = count_sent("\x1b[C")
            page.wait_for_timeout(400)
            r3 = count_sent("\x1b[C")
            check("right stream stops after steering to left via scrub anchor", r3 == r2, f"{r2}->{r3}")
            # release stops both
            touch738("touchEnd", 0, 0)
            page.wait_for_timeout(350)
            l2 = count_sent("\x1b[D")
            r4 = count_sent("\x1b[C")
            page.wait_for_timeout(350)
            check("release stops scrub anchor stream", count_sent("\x1b[D") == l2 and count_sent("\x1b[C") == r4)
            cdp738.detach()

            # #737 — haptic tick on steering direction change (haptics on)
            open_menu()
            page.select_option("#term-haptics", "on")
            close_menu()
            v_before = page.evaluate("() => window.__vibeCount || 0")
            cdp737 = context.new_cdp_session(page)

            def touch737(kind, x, y):
                pts = [] if kind == "touchEnd" else [{"x": x, "y": y}]
                cdp737.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})

            touch737("touchStart", up_cx, up_cy)
            page.wait_for_timeout(600)
            touch737("touchMove", right_cx, right_cy)
            page.wait_for_timeout(250)
            v_after = page.evaluate("() => window.__vibeCount || 0")
            check(
                "haptic tick on steering direction change (haptics on)",
                v_after == v_before + 1,
                f"before={v_before} after={v_after}",
            )
            # no tick on same direction hold
            v_same_before = page.evaluate("() => window.__vibeCount || 0")
            touch737("touchMove", right_cx, right_cy)
            page.wait_for_timeout(200)
            v_same_after = page.evaluate("() => window.__vibeCount || 0")
            check(
                "no haptic tick when steering stays on same key",
                v_same_after == v_same_before,
                f"before={v_same_before} after={v_same_after}",
            )
            touch737("touchEnd", 0, 0)
            cdp737.detach()
            # reset haptics off for remaining checks
            open_menu()
            page.select_option("#term-haptics", "off")
            close_menu()

            # Double-tap on the bar background (corner padding) inserts Tab; a
            # single background tap sends nothing and keys keep single-tap semantics.
            bg_x = kb_box["x"] + 4
            bg_y = kb_box["y"] + 4
            t0 = count_sent("\t")
            page.mouse.click(bg_x, bg_y)
            page.wait_for_timeout(120)
            check("single background tap sends nothing", count_sent("\t") == t0)
            page.mouse.click(bg_x, bg_y)
            check("double-tap on the bar background sends Tab", count_sent("\t") > t0)

            home_box = page.locator('#term-keybar .term-key[aria-label="Home"]').bounding_box()
            assert home_box
            h0 = count_sent("\x1b[H")
            page.mouse.click(home_box["x"] + home_box["width"] / 2, home_box["y"] + home_box["height"] / 2)
            check("single-tap Home still sends exactly one frame", count_sent("\x1b[H") == h0 + 1)

            # #593 — sticky Ctrl consumed by the next typed letter: Ctrl+L must
            # reach readline as \x0c and clear the screen (marker line disappears).
            page.click(".term-pane:not([hidden])")
            page.keyboard.type("echo CTRL_L_MARKER_77")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('CTRL_L_MARKER_77')",
                timeout=15000,
            )
            ctrl_btn = page.locator('#term-keybar .term-key-mod[data-mod="ctrl"]')
            ctrl_btn.click()
            check("Ctrl key shows armed state (aria-pressed)", ctrl_btn.get_attribute("aria-pressed") == "true")
            page.keyboard.press("l")  # → \x0c → readline clear-screen
            wait_for_js(
                page,
                "() => !(document.querySelector('.xterm-rows') || document.body).textContent.includes('CTRL_L_MARKER_77')",
                timeout=8000,
            )
            check("sticky Ctrl+L sends \\x0c and clears the screen", True)
            check("Ctrl disarms after being consumed", ctrl_btn.get_attribute("aria-pressed") == "false")

            # #593 — arrow VT sequences end-to-end through `cat -v` (renders
            # control bytes as ^[ notation), plus hold-to-repeat and Alt prefix.
            # `stty -echo` first: with tty echo on, every raw escape is echoed
            # back and moves the cursor under cat's output, making on-screen
            # counts geometry-dependent; with echo off each sequence leaves
            # exactly one ^[ copy (echo is restored after the session).
            page.keyboard.type("stty -echo")
            page.keyboard.press("Enter")
            page.keyboard.type("cat -v")
            page.keyboard.press("Enter")
            page.keyboard.type("CATUP_1")  # probe: proves cat is running
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('CATUP_1')",
                timeout=15000,
            )
            # Sticky Ctrl + bar-Left → \x1b[1;5D (word motion), then Enter flushes the line.
            ctrl_btn.click()
            page.locator('#term-keybar .term-key[data-dir="left"]').click()
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('^[[1;5D')",
                timeout=8000,
            )
            check("sticky Ctrl+Left sends \\x1b[1;5D (word motion)", True)
            # Hold Up ~900 ms → initial send + repeats (450 ms delay, 90 ms interval).
            up_btn = page.locator('#term-keybar .term-key[data-dir="up"]')
            box = up_btn.bounding_box()
            assert box, "Up arrow has no bounding box"
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(900)
            page.mouse.up()
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => ((document.querySelector('.xterm-rows') || document.body).textContent.split('^[[A').length - 1) >= 3",
                timeout=8000,
            )
            check("holding Up auto-repeats (≥3 ^[[A in ~900 ms)", True)

            # Count WebSocket frames whose decoded bytes equal a marker (e.g. the
            # Up-arrow sequence "\x1b[A") — see the TrackedWS wrapper above.
            # (count_sent is defined in the #598 block above.)

            # #594 — a held arrow must stop repeating when the app loses focus:
            # window blur fires every repeat stopper initKeyBar registered.
            count_a0 = count_sent("\x1b[A")
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(900)  # repeat is running by now (450 ms delay + intervals)
            page.evaluate("() => window.dispatchEvent(new Event('blur'))")
            page.wait_for_timeout(150)
            count_a1 = count_sent("\x1b[A")
            page.wait_for_timeout(700)  # far beyond delay+interval — repeats would pile up if not stopped
            count_a2 = count_sent("\x1b[A")
            page.mouse.up()
            check(
                "holding an arrow stops repeating on window blur",
                count_a1 > count_a0 and count_a2 == count_a1,
                f"before={count_a0} at-blur={count_a1} after-wait={count_a2}",
            )

            # #594 — sliding the pointer off a held arrow stops the repeat.
            count_b0 = count_sent("\x1b[A")
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(900)
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] - 80)  # off the key
            page.wait_for_timeout(150)
            count_b1 = count_sent("\x1b[A")
            page.wait_for_timeout(700)
            count_b2 = count_sent("\x1b[A")
            page.mouse.up()
            check(
                "sliding off a held arrow stops repeating (pointerleave path)",
                count_b1 > count_b0 and count_b2 == count_b1,
                f"before={count_b0} slid-off={count_b1} after-wait={count_b2}",
            )

            # #594 — touch implicitly captures the pointer to the press target, so
            # pointerleave never fires mid-drag: the pointermove bounds check must
            # stop the repeat when a finger slides off the key (real Android path).
            cdp = context.new_cdp_session(page)
            count_c0 = count_sent("\x1b[A")
            touch_x = box["x"] + box["width"] / 2
            touch_y = box["y"] + box["height"] / 2
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": touch_x, "y": touch_y}]})
            page.wait_for_timeout(900)
            # #595 — slide off *every* arrow (up, like the mouse path above): onto
            # an adjacent arrow now steers the stream instead (covered in the
            # #595 block), so "slid off" must mean past all of them.
            cdp.send(
                "Input.dispatchTouchEvent",
                {"type": "touchMove", "touchPoints": [{"x": touch_x, "y": touch_y - 80}]},
            )
            page.wait_for_timeout(150)
            count_c1 = count_sent("\x1b[A")
            page.wait_for_timeout(700)
            count_c2 = count_sent("\x1b[A")
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            check(
                "sliding a finger off a held arrow stops repeating (touch capture path)",
                count_c1 > count_c0 and count_c2 == count_c1,
                f"before={count_c0} slid-off={count_c1} after-wait={count_c2}",
            )
            # Single tap sends exactly one sequence — the trailing click after
            # pointerup must not fire a phantom keypress (#593). Settle briefly,
            # then assert the final on-screen count is exactly one.
            page.locator('#term-keybar .term-key[data-dir="down"]').click()
            page.keyboard.press("Enter")
            page.wait_for_timeout(1200)
            count_b = page.evaluate(
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.split('^[[B').length - 1"
            )
            check("single tap sends exactly one sequence (no phantom)", count_b == 1, f"count={count_b}")
            # Sticky Alt + typed letter → ESC-prefixed meta key.
            page.locator('#term-keybar .term-key-mod[data-mod="alt"]').click()
            page.keyboard.press("b")  # → \x1bb
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('^[b')",
                timeout=8000,
            )
            check("sticky Alt+b sends \\x1bb (meta prefix)", True)
            # #599 QA — the generic ctrlChar remap covers the rest of the
            # Ctrl+letter checklist (R/A/E/U/K/W) plus Alt+f; every single-char
            # consumption disarms, so re-arm before each letter. Count exact WS
            # frames through the TrackedWS wrapper: under `cat -v` the tty is in
            # canonical mode, so ^U/^W are eaten by the line discipline and the
            # bytes stay line-buffered until a newline — the frame log is the
            # reliable proof of the keybar→PTY path (screen state is not).
            for _letter in ("r", "a", "e", "u", "k", "w"):
                ctrl_btn.click()
                page.keyboard.press(_letter)
            page.locator('#term-keybar .term-key-mod[data-mod="alt"]').click()
            page.keyboard.press("f")  # → \x1bf
            mods_ok = page.evaluate(
                "() => ['\\x12', '\\x01', '\\x05', '\\x15', '\\x0b', '\\x17', '\\x1bf']"
                ".every((m) => (window.__sentLog || []).includes(m))"
            )
            check("sticky Ctrl+R/A/E/U/K/W and Alt+f send their control/meta bytes", mods_ok)
            # Flush any line-buffered residue under cat so the next ^D sees an
            # empty buffer and delivers real EOF (canonical-mode semantics).
            page.keyboard.press("Enter")
            # Ctrl+D → EOF ends cat; the shell probe proves the prompt is back
            # (a still-running cat would echo the probe literally, never expand $((6*7))).
            ctrl_btn.click()
            page.keyboard.press("d")  # → \x04 → EOF
            page.keyboard.type("echo PROBE_$((6*7))")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('PROBE_42')",
                timeout=15000,
            )
            check("Ctrl+D ends cat and the shell prompt is back", True)
            # Restore tty echo for the tests that follow (readline keeps whatever
            # termios state it found at the prompt).
            page.keyboard.type("stty echo")
            page.keyboard.press("Enter")

            # #594 — sticky Ctrl+C delivers SIGINT to a running job (exit 130).
            page.keyboard.type("sleep 30")
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)  # let sleep start before the interrupt
            ctrl_btn.click()
            page.keyboard.press("c")  # → \x03 → SIGINT
            page.keyboard.type("echo EXIT_$?")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('EXIT_130')",
                timeout=15000,
            )
            check("sticky Ctrl+C sends \\x03 and kills a running job (exit 130)", True)

            # Round-trip: the echoed command line differs from the command's
            # output, so seeing the output proves bytes came back from the PTY.
            page.click(".term-pane:not([hidden])")
            page.keyboard.type("printf 'TERM_PWA_%s\\n' OK42")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.xterm-rows') || document.body).textContent.includes('TERM_PWA_OK42')",
                timeout=15000,
            )
            check("PTY round-trip: command output renders in the terminal", True)

            _check_osc52_clipboard(page, base)

            # ── suggestions: live chip strip + pure suggest.js model ─────────
            page.click(".term-pane:not([hidden])")
            page.keyboard.press("Control+U")
            page.keyboard.type("ec")
            page.wait_for_selector(
                "#term-suggest:not([hidden]) .term-suggest-chip[data-kind='command']",
                timeout=8000,
            )
            echo_chip = page.locator("#term-suggest .term-suggest-chip", has_text="echo").first
            check("suggestion strip shows command candidates", echo_chip.count() == 1)
            # #270/#742 — completion chips are tap targets too (phone has no hardware keyboard).
            res = measure_targets(page)
            check("suggestion chips ≥18 px", not bad_targets(res), str(bad_targets(res))[:600])
            echo_chip.click()
            wait_for_js(
                page,
                "() => (document.querySelector('.term-pane:not([hidden]) .xterm-rows') || document.body)"
                ".textContent.includes('echo')",
                timeout=8000,
            )
            check("accepting a chip inserts the completion into the prompt", True)
            page.keyboard.press("Enter")
            # History: the submitted command is recorded and suggested by prefix.
            page.wait_for_timeout(400)
            page.keyboard.type("ech")
            wait_for_js(
                page,
                "() => !!document.querySelector(`#term-suggest .term-suggest-chip[data-kind='history']`)",
                timeout=8000,
            )
            check("recent commands are suggested from history", True)
            page.keyboard.press("Control+C")

            suggest_checks = page.evaluate("""async () => {
                const mod = await import('/static/terminal/suggest.js');
                const tracker = mod.createInputTracker();
                const a = tracker.feed('cd Doc');
                const token = mod.currentToken(a.line);
                const dirBytes = mod.inputBytesFor(
                    { value: 'Documents/', kind: 'dir', replace: 'word' }, a.line);
                const histBytes = mod.inputBytesFor(
                    { value: 'cd Documents', kind: 'history', replace: 'line' }, a.line);
                const afterDir = mod.lineAfterSuggestion(
                    a.line, { value: 'Documents/', kind: 'dir', replace: 'word' });
                const cleared = new mod.createInputTracker();
                cleared.feed('abc');
                const clearedLine = cleared.feed('\\x7f\\x7f\\x15').line;
                const arrows = mod.createInputTracker();
                const arrowDirty = arrows.feed('\\x1b[A').dirty;
                const tabber = mod.createInputTracker();
                const tabDirty = tabber.feed('ec\\t').dirty;
                const submitted = tabber.feed('\\r').submitted;
                return { token, dirBytes, histBytes, afterDir, clearedLine,
                         arrowDirty, tabDirty, submitted };
            }""")
            check(
                "suggest.js extracts the token and its position",
                suggest_checks["token"]["word"] == "Doc"
                and suggest_checks["token"]["commandPosition"] is False
                and suggest_checks["afterDir"] == "cd Documents/",
                json.dumps(suggest_checks),
            )
            check(
                "suggest.js builds replacement bytes (word + line)",
                suggest_checks["dirBytes"] == "\x7f\x7f\x7fDocuments/"
                and suggest_checks["histBytes"] == "\x15cd Documents",
                json.dumps(suggest_checks),
            )
            check(
                "suggest.js clears on backspace/Ctrl+U and flags dirty input",
                suggest_checks["clearedLine"] == ""
                and suggest_checks["arrowDirty"] is True
                and suggest_checks["tabDirty"] is True
                and suggest_checks["submitted"] == "ec",
                json.dumps(suggest_checks),
            )

            # ---- tabs: + opens a new tab straight into a shell (#750) ----
            page.click("#term-tab-add")
            wait_for_js(page, "() => document.querySelectorAll('#term-tab-list .term-tab').length === 2", timeout=8000)
            check("+ adds a second tab", page.locator("#term-tab-list .term-tab").count() == 2)
            check("no shell-login card is shown", page.locator("#term-shell-login").count() == 0)
            # #750 - the new tab targets the host shell directly (activateTab
            # persists it), with no login prompt; prove it by running a command.
            saved_tabs = page.evaluate(
                "() => (JSON.parse(localStorage.getItem('ethos-terminal-pwa-tabs') || 'null') || {}).tabs || []"
            )
            check(
                "new tab opens straight into a host shell (#750)",
                len(saved_tabs) == 2 and saved_tabs[-1].get("target") == "host",
                json.dumps(saved_tabs),
            )
            wait_for_js(page, "() => document.getElementById('term-pill').textContent === 'host'", timeout=15000)
            page.click(".term-pane:not([hidden])")
            page.keyboard.type("echo PWA750_$((6*7))")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.term-pane:not([hidden]) .xterm-rows') || document.body)"
                ".textContent.includes('PWA750_42')",
                timeout=15000,
            )
            check("new tab is a working shell - no login prompt (#750)", True)

            # #594 — switching tabs disarms sticky modifiers (activateTab calls
            # disarmKeyModifiers), so an armed Ctrl cannot leak into another session.
            ctrl_btn.click()
            check("Ctrl armed before the tab switch", ctrl_btn.get_attribute("aria-pressed") == "true")
            page.click("#term-tab-list .term-tab:first-child")
            wait_for_js(
                page,
                "() => document.querySelector('#term-keybar .term-key-mod[data-mod=\"ctrl\"]').getAttribute('aria-pressed') === 'false'",
                timeout=5000,
            )
            check("switching tabs disarms the sticky Ctrl", True)

            # ── #735 — switching tabs must also stop an active keybar hold: the
            # repeat stream belongs to the session you were holding on, and
            # activateTab() runs keybarRepeatStoppers (the window-blur path), so
            # frames never follow into the newly activated tab. ─────────────
            fn735 = page.locator("#term-keybar [data-fn]")
            if fn735.get_attribute("aria-pressed") == "true":
                fn735.click()  # ensure the normal page (arrows visible) for the hold
                page.wait_for_timeout(100)
            cdp735 = context.new_cdp_session(page)

            def touch735(kind, x, y):
                pts = [] if kind == "touchEnd" else [{"x": x, "y": y, "id": 0}]
                cdp735.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})

            up735 = page.locator('#term-keybar .term-key[data-dir="up"]').bounding_box()
            assert up735
            touch735("touchStart", up735["x"] + up735["width"] / 2, up735["y"] + up735["height"] / 2)
            page.wait_for_timeout(750)  # past the repeat delay → frames flowing
            a0 = count_sent("\x1b[A")
            check("hold Up repeats before the tab switch (#735)", a0 > 0, f"frames={a0}")
            page.click("#term-tab-list .term-tab:nth-child(2)")  # real switch to tab 2
            page.wait_for_timeout(450)
            a1 = count_sent("\x1b[A")
            check("tab switch stops the held stream (#735)", a1 == a0, f"{a0}->{a1}")
            touch735("touchEnd", 0, 0)
            page.wait_for_timeout(200)
            home735 = page.locator('#term-keybar .term-key[aria-label="Home"]').bounding_box()
            assert home735
            h0 = count_sent("\x1b[H")
            page.mouse.click(home735["x"] + home735["width"] / 2, home735["y"] + home735["height"] / 2)
            check("fresh tap works after the tab-switch stop (#735)", count_sent("\x1b[H") == h0 + 1)
            cdp735.detach()

            # ── session restore: a saved tab list re-attaches both tmux sids ──
            saved = page.evaluate("() => JSON.parse(localStorage.getItem('ethos-terminal-pwa-tabs') || 'null')")
            base_tab = (saved or {}).get("tabs", [None])[0] if saved else None
            if base_tab:
                second = {"sid": "22222222-2222-4222-8222-222222222222", "target": "host", "login": "tab2"}
                page.evaluate(
                    "(payload) => localStorage.setItem('ethos-terminal-pwa-tabs', JSON.stringify(payload))",
                    {"active": second["sid"], "tabs": [base_tab, second]},
                )
                page.reload()
                page.locator("#term-main").wait_for(state="visible", timeout=15000)
                wait_for_js(
                    page, "() => document.querySelectorAll('#term-tab-list .term-tab').length === 2", timeout=15000
                )
                check("two tabs restore after reload", page.locator("#term-tab-list .term-tab").count() == 2)
                wait_for_js(page, "document.getElementById('term-pill').textContent === 'tab2'", timeout=15000)
                check("restored active tab reconnects", True)
                page.click("#term-tab-list .term-tab:first-child")
                wait_for_js(page, "document.getElementById('term-pill').textContent === 'host'", timeout=15000)
                wait_for_js(
                    page,
                    "() => (document.querySelector('.term-pane:not([hidden]) .xterm-rows') || document.body)"
                    ".textContent.includes('TERM_PWA_OK42')",
                    timeout=15000,
                )
                check("switching back re-attaches the first tab's session", True)
            else:
                check("tabs persist to localStorage", False, "no saved tab payload")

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

            # ── #594 — desktop (pointer: fine): the key bar stays hidden ─────
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(admin_token)});")
            page = context.new_page()
            page.goto(base + "/terminal?target=host")
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            desktop_keybar = page.evaluate(
                """() => {
                    const el = document.getElementById('term-keybar');
                    if (!el) return { exists: false };
                    return {
                        exists: true,
                        hiddenAttr: el.hasAttribute('hidden'),
                        display: getComputedStyle(el).display,
                    };
                }"""
            )
            check(
                "key bar is hidden on desktop (pointer: fine)",
                desktop_keybar.get("exists") is True
                and desktop_keybar.get("hiddenAttr") is True
                and desktop_keybar.get("display") == "none",
                json.dumps(desktop_keybar),
            )
            context.close()

            # ---- #750 - escape hatch: ?target=login still offers the in-PTY login ----
            context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            context.add_init_script(f"localStorage.setItem('token', {json.dumps(admin_token)});")
            page = context.new_page()
            page.goto(base + "/terminal?target=login")
            page.locator("#term-main").wait_for(state="visible", timeout=15000)
            wait_for_js(
                page,
                "() => (document.querySelector('.term-pane:not([hidden]) .xterm-rows') || document.body)"
                ".textContent.includes('login:')",
                timeout=15000,
            )
            check("escape hatch ?target=login still prompts for login (#750)", True)
            page.keyboard.type("no_such_user_ethos")
            page.keyboard.press("Enter")
            wait_for_js(
                page,
                "() => (document.querySelector('.term-pane:not([hidden]) .xterm-rows') || document.body)"
                ".textContent.includes('Login failed')",
                timeout=15000,
            )
            check("failed login retries the prompt via escape hatch (#750)", True)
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
