"""Playwright regression — phone shell usability (#35).

At a 390x844 touch viewport the shell must be usable without a mouse:

  * app windows are full-screen and the drag/resize chrome (resize handles,
    maximize button) is hidden;
  * File Manager items open with a SINGLE tap (desktop keeps dblclick);
  * a long-press raises the same context menu as right-click;
  * folders navigate by tap and the back button works;
  * the sidebar collapses into an off-canvas drawer opened by the hamburger
    button, dismissed by its backdrop.

Touch input is injected as TRUSTED events through CDP
(``Input.dispatchTouchEvent``) — the same pipeline a real phone uses. An
earlier revision dispatched synthetic ``TouchEvent`` objects from
``page.evaluate``; on the QA VM that raced with the app's ``preventDefault``
and randomly destroyed the evaluate execution context ("Execution context
was destroyed, most likely because of a navigation") even though the tap
itself worked. Trusted CDP touches are also a stronger test: they exercise
the browser's real touch → compatibility-mouse-event pipeline, so the
tap-to-open ``preventDefault`` is verified behaviourally (no synthetic click
reaches file items).

Fixtures are created through the API under ``/home/<ETHOS_TEST_USER>`` (the
logged-in account always owns its home) and removed again at the end.

Run:  ETHOS_TEST_PASSWORD=*** .venv/bin/python tests/test_mobile_shell.py
      ETHOS_TEST_BASE=http://127.0.0.1:9002 ...   # against an isolated instance
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from ui_wait import wait_for_js  # CSP-safe wait (no unsafe-eval on the QA VM)

BASE = os.getenv("ETHOS_TEST_BASE", "http://localhost:9000").rstrip("/")
USER = os.getenv("ETHOS_TEST_USER", "marcin")

# The test only mutates its own fixture dir under the test user's home, but
# still refuse obviously wrong targets.
_ALLOWED_HOSTS = ("localhost", "127.0.0.1")

# QA VMs authenticate through PAM, which can take ~18 s per login under load;
# keep every HTTP timeout well above that.
_HTTP_TIMEOUT = 45

# 1x1 transparent PNG — a real image so the preview panel loads cleanly.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# 0.2 s black-frame H.264 MP4 (1536 B, generated with ffmpeg -f lavfi color=black
# +faststart) — a genuinely playable clip so the video player opens and stays
# open; an empty file fires onerror instantly and the player tears itself down.]
MP4_B64 = (
    "AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAMVbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAMgAAQAAAQAA"
    "AAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAA"
    "AkB0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAMgAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAA"
    "AAAAAAAAAAAAAABAAAAAACAAAAAgAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAADIAAAAAAABAAAAAAG4bWRpYQAAACBtZGhk"
    "AAAAAAAAAAAAAAAAAAAoAAAACABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABY21p"
    "bmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAASNzdGJsAAAAv3N0c2QA"
    "AAAAAAAAAQAAAK9hdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAACAAIABIAAAASAAAAAAAAAABFUxhdmM2Mi4xMS4xMDAgbGli"
    "eDI2NAAAAAAAAAAAAAAAGP//AAAANWF2Y0MBZAAK/+EAGGdkAAqs2UlsBEAAAAMAQAAAAwKDxIllgAEABmjr48siwP34+AAAAAAQ"
    "cGFzcAAAAAEAAAABAAAAFGJ0cnQAAAAAAABtOAAAAAAAAAAYc3R0cwAAAAAAAAABAAAAAQAACAAAAAAcc3RzYwAAAAAAAAABAAAA"
    "AQAAAAEAAAABAAAAFHN0c3oAAAAAAAACuwAAAAEAAAAUc3RjbwAAAAAAAAABAAADRQAAAGF1ZHRhAAAAWW1ldGEAAAAAAAAAIWhk"
    "bHIAAAAAAAAAAG1kaXJhcHBsAAAAAAAAAAAAAAAALGlsc3QAAAAkqXRvbwAAABxkYXRhAAAAAQAAAABMYXZmNjIuMy4xMDAAAAAI"
    "ZnJlZQAAAsNtZGF0AAACnwYF//+b3EXpvebZSLeWLNgg2SPu73gyNjQgLSBjb3JlIDE2NSAtIEguMjY0L01QRUctNCBBVkMgY29k"
    "ZWMgLSBDb3B5bGVmdCAyMDAzLTIwMjUgLSBodHRwOi8vd3d3LnZpZGVvbGFuLm9yZy94MjY0Lmh0bWwgLSBvcHRpb25zOiBjYWJh"
    "Yz0xIHJlZj0zIGRlYmxvY2s9MTowOjAgYW5hbHlzZT0weDM6MHgxMTMgbWU9aGV4IHN1Ym1lPTcgcHN5PTEgcHN5X3JkPTEuMDA6"
    "MC4wMCBtaXhlZF9yZWY9MSBtZV9yYW5nZT0xNiBjaHJvbWFfbWU9MSB0cmVsbGlzPTEgOHg4ZGN0PTEgY3FtPTAgZGVhZHpvbmU9"
    "MjEsMTEgZmFzdF9wc2tpcD0xIGNocm9tYV9xcF9vZmZzZXQ9LTIgdGhyZWFkcz0xIGxvb2thaGVhZF90aHJlYWRzPTEgc2xpY2Vk"
    "X3RocmVhZHM9MCBucj0wIGRlY2ltYXRlPTEgaW50ZXJsYWNlZD0wIGJsdXJheV9jb21wYXQ9MCBjb25zdHJhaW5lZF9pbnRyYT0w"
    "IGJmcmFtZXM9MyBiX3B5cmFtaWQ9MiBiX2FkYXB0PTEgYl9iaWFzPTAgZGlyZWN0PTEgd2VpZ2h0Yj0xIG9wZW5fZ29wPTAgd2Vp"
    "Z2h0cD0yIGtleWludD0yNTAga2V5aW50X21pbj01IHNjZW5lY3V0PTQwIGludHJhX3JlZnJlc2g9MCByY19sb29rYWhlYWQ9NDAg"
    "cmM9Y3JmIG1idHJlZT0xIGNyZj0yMy4wIHFjb21wPTAuNjAgcXBtaW49MCBxcG1heD02OSBxcHN0ZXA9NCBpcF9yYXRpbz0xLjQw"
    "IGFxPTE6MS4wMACAAAAAFGWIhAA///73aJ8Cm15hqoDXRY7/"
)

# Console noise that an empty clip.mp4 (or a missing package icon) may produce;
# anything else counts as a real page error.
_BENIGN_CONSOLE = ("video", "media", "decode", "empty source", "not supported", "favicon", "404", "manifest", "416")

# Counts compatibility clicks that land on file items. The phone tap-to-open
# path calls preventDefault() on touchend, which must suppress the synthetic
# click — otherwise fmSelectItem would run against the *new* listing after a
# folder navigation.
JS_CLICK_COUNTER = """
window.__itemClicks = 0;
document.addEventListener('click', (e) => {
    if (e.target.closest && e.target.closest('.fm-file-item, .fm-list-row')) window.__itemClicks++;
}, true);
"""

JS_WINDOW_GEOMETRY = """
() => {
    const w = document.querySelector('[data-testid="window-files"]');
    if (!w) return { error: 'files window not found' };
    const r = w.getBoundingClientRect();
    const handle = w.querySelector('.resize-handle');
    const maxBtn = w.querySelector('.maximize-btn');
    return {
        left: r.left, width: r.width, height: r.height,
        vw: window.innerWidth, vh: window.innerHeight,
        handleDisplay: handle ? getComputedStyle(handle).display : 'missing',
        maxClass: maxBtn ? maxBtn.className : 'missing',
        maxDisplay: maxBtn ? getComputedStyle(maxBtn).display : 'missing',
    };
}
"""

JS_SIDEBAR_BOX = """
() => {
    const sb = document.querySelector('[data-testid="window-files"] .fm-sidebar');
    if (!sb) return { error: 'sidebar not found' };
    const r = sb.getBoundingClientRect();
    return { x: r.x, width: r.width, drawerOpen: sb.classList.contains('drawer-open') };
}
"""

# Element centre for CDP touch injection — a synchronous evaluate (no awaits
# inside the page), so it cannot race with anything.
JS_CENTER = """
(sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { x: Math.round(r.left + r.width / 2),
             y: Math.round(r.top + Math.min(24, r.height / 2)) };
}
"""


def _require_test_password() -> str:
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


def _api_login(password: str) -> str:
    body = json.dumps({"username": USER, "password": password}).encode()
    req = urllib.request.Request(
        f"{BASE}/api/auth/login",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read().decode())
    token = data.get("token") or ""
    if not token:
        raise SystemExit(f"login returned no token: {data}")
    return token


def _api(method: str, path: str, token: str, body=None):
    req = urllib.request.Request(
        f"{BASE}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _upload(token: str, directory: str, filename: str, data: bytes) -> int:
    boundary = "----ethosmobileshell"
    payload = b"".join(
        [
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode(),
            data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    req = urllib.request.Request(
        f"{BASE}/api/files/upload?path={urllib.parse.quote(directory)}",
        data=payload,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def main() -> int:
    if not any(host in BASE for host in _ALLOWED_HOSTS):
        raise SystemExit(f"refusing to run a UI test against {BASE!r}")
    password = _require_test_password()
    token = _api_login(password)

    home = f"/home/{USER}"
    fixture = f"{home}/ethos-mobile-test"
    # Best-effort reset so repeated runs are idempotent (409s are fine below).
    _api("DELETE", "/api/files", token, {"path": fixture})
    st, detail = _api("POST", "/api/files/mkdir", token, {"path": fixture})
    if st not in (200, 201, 409):
        raise SystemExit(f"cannot create fixture dir {fixture}: HTTP {st} {detail[:200]}")
    up = _upload(token, fixture, "photo.png", PNG_1X1)
    if up not in (200, 201):
        raise SystemExit(f"photo.png upload failed: HTTP {up}")
    up = _upload(token, fixture, "clip.mp4", base64.b64decode(MP4_B64))
    if up not in (200, 201):
        raise SystemExit(f"clip.mp4 upload failed: HTTP {up}")
    st, _ = _api("POST", "/api/files/mkdir", token, {"path": f"{fixture}/subdir"})
    if st not in (200, 201, 409):
        raise SystemExit(f"subdir creation failed: HTTP {st}")

    from playwright.sync_api import sync_playwright

    failures = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok and detail else ""))
        if not ok:
            failures.append(name)

    win = '[data-testid="window-files"]'
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
            # Authenticated session + open Files directly in the fixture dir.
            ctx.add_init_script(
                f"localStorage.setItem('token', {json.dumps(token)});"
                # #152 makes the card-grid shell the default on phone viewports;
                # this test covers the #35 classic phone window layout, which is
                # still selectable via the 'windows' variant (cards: test_card_shell).
                "localStorage.setItem('ethos-shell-variant', 'windows');"
                # The app persists last-path RAW (_fmSavePref('ethos-fm-last-path',
                # state.path)) and _fmPref reads it back without JSON.parse — only
                # ethos-fm-sort is JSON-encoded. Seeding a double-encoded value puts
                # literal quotes into state.path, the listing 404s and fmLoad falls
                # back to Home (#35 QA VM failure).
                f"localStorage.setItem('ethos-fm-last-path', {json.dumps(fixture)});" + JS_CLICK_COUNTER
            )
            page = ctx.new_page()
            cdp = ctx.new_cdp_session(page)
            page_errors, console_errors = [], []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

            def center(sel: str):
                pos = page.evaluate(JS_CENTER, sel)
                if not pos:
                    raise AssertionError(f"no element for {sel}")
                return pos

            def touch(kind: str, sel: str):
                """Trusted CDP touch on an element: tap or long-press (>450 ms)."""
                c = center(sel)
                pts = [{"x": c["x"], "y": c["y"]}]
                cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pts})
                time.sleep(0.7 if kind == "long" else 0.05)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

            try:
                # QA VM: the service may have just been restarted by the sync
                # and PAM logins can take ~30 s cold — give navigation room.
                page.goto(BASE, wait_until="domcontentloaded", timeout=90_000)
                # The taskbar is display:none on phone viewports (#35 CSS) —
                # wait for attachment, not visibility.
                page.wait_for_selector("#taskbar", state="attached", timeout=45_000)
                wait_for_js(page, "typeof window.openApp === 'function'", timeout=45_000)
                page.evaluate("window.openApp('files')")
                page.wait_for_selector(f"{win} .fm-file-item", timeout=15_000)
                page.wait_for_timeout(400)

                # ── 1. Full-screen window, no drag/resize chrome ─────────────
                geo = page.evaluate(JS_WINDOW_GEOMETRY)
                check(
                    "window is full-screen on a phone viewport",
                    not geo.get("error") and abs(geo.get("left", -1)) <= 1 and abs(geo.get("width", 0) - 390) <= 1,
                    json.dumps(geo),
                )
                check("resize handles are hidden", geo.get("handleDisplay") == "none", str(geo))
                check("maximize button is hidden", geo.get("maxDisplay") == "none", str(geo))

                # ── 2. Long-press raises the context menu ────────────────────
                touch("long", f'{win} .fm-file-item[data-name="photo.png"]')
                menu = page.locator('[data-testid="fm-ctx-menu"]')
                try:
                    menu.wait_for(state="visible", timeout=3_000)
                except Exception:
                    probe = page.evaluate("""() => {
                        const c = document.querySelector('[data-testid="window-files"] .fm-content');
                        return { wired: c ? (c.dataset.fmTouchWired || 'none') : 'no-content',
                                 menus: document.querySelectorAll('.fm-context-menu').length };
                    }""")
                    check("long-press shows the context menu", False, f"probe={probe} page_errors={page_errors[:3]}")
                    raise
                check("long-press shows the context menu", menu.is_visible())
                check("context menu has actions", menu.locator(".fm-ctx-item").count() > 0)
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
                check("Escape closes the long-press menu", page.locator('[data-testid="fm-ctx-menu"]').count() == 0)

                # ── 3. Single tap opens a photo (preview or Photos package) ──
                touch("tap", f'{win} .fm-file-item[data-name="photo.png"]')
                opened = page.wait_for_selector(
                    '[data-testid="fm-preview-panel"], [data-testid="window-pkg-ethos-photos"]', timeout=6_000
                )
                check("single tap opens the photo", opened is not None)
                if page.locator('[data-testid="fm-preview-panel"]').count():
                    page.locator('[data-testid="fm-preview-close"]').click()
                    page.wait_for_timeout(250)
                elif page.locator('[data-testid="window-pkg-ethos-photos"]').count():
                    page.evaluate("""() => {
                        const w = document.querySelector('[data-testid="window-pkg-ethos-photos"]');
                        w?.querySelector('.close-btn')?.click();
                    }""")
                    page.wait_for_timeout(250)

                # ── 4. Single tap plays a video ──────────────────────────────
                touch("tap", f'{win} .fm-file-item[data-name="clip.mp4"]')
                try:
                    # The overlay div itself is zero-sized (its children are
                    # position:fixed), so Playwright never sees it as visible —
                    # wait for the sized <video> inside instead.
                    page.wait_for_selector(".fm-video-overlay video", timeout=5_000)
                    check("single tap opens the video player", True)
                except Exception:
                    check("single tap opens the video player", False, "no .fm-video-overlay video")
                check("video element rendered", page.locator(".fm-video-overlay video").count() > 0)
                page.evaluate("window.fmCloseVideoPlayer && window.fmCloseVideoPlayer()")
                page.wait_for_timeout(300)

                # ── 5. Single tap navigates into a folder; back works ────────
                touch("tap", f'{win} .fm-file-item[data-name="subdir"]')
                page.wait_for_timeout(600)
                crumb = page.locator(f"{win} .fm-breadcrumb").first.text_content() or ""
                check("single tap navigates into a folder", "subdir" in crumb, crumb)
                # The tap must not also fire a compatibility click on the item
                # (preventDefault on touchend suppresses it); a stray click
                # would run fmSelectItem against the *new* listing.
                clicks = page.evaluate("window.__itemClicks || 0")
                check("tap suppressed the synthetic click", clicks == 0, f"{clicks} item click(s)")
                page.locator(f'{win} [data-testid="fm-nav-back"]').click()
                page.wait_for_timeout(600)
                crumb = page.locator(f"{win} .fm-breadcrumb").first.text_content() or ""
                check(
                    "back button returns to the fixture dir",
                    "subdir" not in crumb and page.locator(f'{win} .fm-file-item[data-name="photo.png"]').count() > 0,
                    crumb,
                )

                # ── 6. Sidebar is an off-canvas drawer on phones ─────────────
                box = page.evaluate(JS_SIDEBAR_BOX)
                check(
                    "sidebar starts off-canvas",
                    not box.get("error") and box.get("x", 1) + box.get("width", 0) <= 0.5,
                    json.dumps(box),
                )
                page.locator(f"{win} .fm-toolbar-nav .fm-nav-btn").first.tap()
                page.wait_for_timeout(400)
                box = page.evaluate(JS_SIDEBAR_BOX)
                check(
                    "hamburger opens the drawer",
                    box.get("drawerOpen") is True and box.get("x", -1) >= 0,
                    json.dumps(box),
                )
                check("drawer shows a backdrop", page.locator('[data-testid="fm-drawer-backdrop"]').count() == 1)
                # The backdrop spans the whole window, but the open drawer
                # (z-index 60 > 55) covers its left part — tap the visible
                # strip right of the drawer, exactly where a user would.
                sb_box = page.evaluate(JS_SIDEBAR_BOX)
                tap_x = int(((sb_box.get("x", 0) + sb_box.get("width", 0)) + 390) / 2)
                page.locator('[data-testid="fm-drawer-backdrop"]').tap(position={"x": tap_x, "y": 500})
                page.wait_for_timeout(400)
                box = page.evaluate(JS_SIDEBAR_BOX)
                check(
                    "backdrop tap closes the drawer",
                    box.get("drawerOpen") is False and page.locator('[data-testid="fm-drawer-backdrop"]').count() == 0,
                    json.dumps(box),
                )

                # ── 7. Wide touch viewport: tap-to-open still works (#228) ──
                # A phone in landscape, a tablet or "Desktop site" mode reports
                # a viewport wider than 768 px — the drawer layout does not
                # apply there, but a touch-primary device must still open items
                # with a single tap (double-click does not exist on touch).
                ctx2 = browser.new_context(viewport={"width": 1024, "height": 768}, has_touch=True)
                ctx2.add_init_script(
                    f"localStorage.setItem('token', {json.dumps(token)});"
                    "localStorage.setItem('ethos-shell-variant', 'windows');"
                    f"localStorage.setItem('ethos-fm-last-path', {json.dumps(fixture)});"
                )
                page2 = ctx2.new_page()
                cdp2 = ctx2.new_cdp_session(page2)
                try:
                    page2.goto(BASE, wait_until="domcontentloaded", timeout=90_000)
                    page2.wait_for_selector("#taskbar", state="attached", timeout=45_000)
                    wait_for_js(page2, "typeof window.openApp === 'function'", timeout=45_000)
                    page2.evaluate("window.openApp('files')")
                    page2.wait_for_selector(f"{win} .fm-file-item", timeout=15_000)
                    page2.wait_for_timeout(400)
                    pos = page2.evaluate(JS_CENTER, f'{win} .fm-file-item[data-name="subdir"]')
                    if not pos:
                        check("wide touch viewport: single tap navigates into a folder (#228)", False, "no subdir item")
                    else:
                        cdp2.send(
                            "Input.dispatchTouchEvent",
                            {"type": "touchStart", "touchPoints": [{"x": pos["x"], "y": pos["y"]}]},
                        )
                        time.sleep(0.05)
                        cdp2.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                        page2.wait_for_timeout(600)
                        crumb2 = page2.locator(f"{win} .fm-breadcrumb").first.text_content() or ""
                        check(
                            "wide touch viewport: single tap navigates into a folder (#228)", "subdir" in crumb2, crumb2
                        )
                finally:
                    ctx2.close()

                # ── 7b. Card shell (default phone layout, #152): tap opens items (#350) ──
                # 'auto' — the default variant — renders cards below 768 px, so this
                # is the layout a real phone actually gets. Cards are not registered
                # in openWindows, so _getActiveFmRoot() needs its card-shell fallback;
                # without it every tap silently did nothing here (#350).
                ctx3 = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
                ctx3.add_init_script(
                    f"localStorage.setItem('token', {json.dumps(token)});"
                    f"localStorage.setItem('ethos-fm-last-path', {json.dumps(fixture)});"
                )
                page3 = ctx3.new_page()
                cdp3 = ctx3.new_cdp_session(page3)
                errs3: list[str] = []
                page3.on("pageerror", lambda e: errs3.append(str(e)))
                try:
                    page3.goto(BASE, wait_until="domcontentloaded", timeout=90_000)
                    page3.wait_for_selector("#taskbar", state="attached", timeout=45_000)
                    wait_for_js(page3, "typeof window.openApp === 'function'", timeout=45_000)
                    page3.evaluate("window.openApp('files')")
                    # #shell-cards is created lazily by _ensureGrid() with the first
                    # card — wait for the Files card itself instead.
                    card = '[data-testid="shell-card-files"]'
                    page3.wait_for_selector(f"{card} .fm-file-item", timeout=20_000)
                    page3.wait_for_timeout(400)

                    def tap3(sel: str):
                        pos = page3.evaluate(JS_CENTER, sel)
                        if not pos:
                            raise AssertionError(f"no element for {sel}")
                        cdp3.send(
                            "Input.dispatchTouchEvent",
                            {"type": "touchStart", "touchPoints": [{"x": pos["x"], "y": pos["y"]}]},
                        )
                        time.sleep(0.05)
                        cdp3.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

                    # Tap a folder → navigate into it.
                    tap3(f'{card} .fm-file-item[data-name="subdir"]')
                    page3.wait_for_timeout(700)
                    crumb3 = page3.locator(f"{card} .fm-breadcrumb").first.text_content() or ""
                    check("card shell: single tap navigates into a folder (#350)", "subdir" in crumb3, crumb3)

                    # Back out, then tap a file → preview panel (or Photos package).
                    page3.locator(f'{card} [data-testid="fm-nav-back"]').click()
                    page3.wait_for_timeout(600)
                    tap3(f'{card} .fm-file-item[data-name="photo.png"]')
                    try:
                        opened3 = page3.wait_for_selector(
                            '[data-testid="fm-preview-panel"], [data-testid^="window-pkg-ethos-photos"]', timeout=6_000
                        )
                        check("card shell: single tap opens a file (#350)", opened3 is not None)
                    except Exception:
                        check("card shell: single tap opens a file (#350)", False, "no preview panel")
                    if page3.locator('[data-testid="fm-preview-panel"]').count():
                        page3.locator('[data-testid="fm-preview-close"]').click()
                        page3.wait_for_timeout(250)
                    check("card shell: no uncaught page errors", not errs3, "; ".join(errs3[:3]))
                finally:
                    ctx3.close()

                # ── 8. No unexpected JS errors ───────────────────────────────
                check("no uncaught page errors", not page_errors, "; ".join(page_errors[:3]))
                real = [m for m in console_errors if not any(b in m.lower() for b in _BENIGN_CONSOLE)]
                check("no unexpected console errors", not real, "; ".join(real[:3]))
            finally:
                browser.close()
    finally:
        # Clean up the fixture dir (best effort — moves to trash).
        _api("DELETE", "/api/files", token, {"path": fixture})

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)} failed): {', '.join(failures)}")
        return 1
    print("RESULT: PASS (all checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
