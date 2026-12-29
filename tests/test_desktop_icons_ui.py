#!/usr/bin/env python3
"""Playwright coverage for desktop app icon placement.

Boots an isolated EthOS instance and verifies drawer drops, collision handling,
desktop-icon movement, per-user layout persistence, and the #725 App Drawer
organization (manifest categories, favorites, hide/restore, drag-reorder).

Run: .venv/bin/python tests/test_desktop_icons_ui.py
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
DATA = tempfile.mkdtemp(prefix="ethos-desktop-icons-ui-")
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "desktop-icons-ui-test",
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


def drop_from_drawer(page, app_id: str, col: int, row: int) -> None:
    page.evaluate(
        """({appId, col, row}) => {
        const container = document.getElementById('desktopIcons');
        const rect = container.getBoundingClientRect();
        const barHeight = parseFloat(getComputedStyle(document.documentElement)
            .getPropertyValue('--topbar-h')) || 42;
        const x = rect.left + 24 + col * 104 + 48;
        const y = rect.top + barHeight + 16 + row * 108 + 50;
        const transfer = new DataTransfer();
        transfer.setData('text/plain', appId);
        document.body.dispatchEvent(new DragEvent('drop', {
            bubbles: true, cancelable: true, clientX: x, clientY: y,
            dataTransfer: transfer,
        }));
    }""",
        {"appId": app_id, "col": col, "row": row},
    )


def drop_pinned_icon(page, app_id: str, col: int, row: int) -> None:
    page.evaluate(
        """({appId, col, row}) => {
        const container = document.getElementById('desktopIcons');
        const rect = container.getBoundingClientRect();
        const barHeight = parseFloat(getComputedStyle(document.documentElement)
            .getPropertyValue('--topbar-h')) || 42;
        const x = rect.left + 24 + col * 104 + 48;
        const y = rect.top + barHeight + 16 + row * 108 + 50;
        const transfer = new DataTransfer();
        transfer.setData('application/x-ethos-desktop-icon', appId);
        container.dispatchEvent(new DragEvent('drop', {
            bubbles: true, cancelable: true, clientX: x, clientY: y,
            dataTransfer: transfer,
        }));
    }""",
        {"appId": app_id, "col": col, "row": row},
    )


def cell_for(page, app_id: str) -> dict:
    return page.locator(f'[data-testid="desktop-icon-{app_id}"]').evaluate("""el => {
        const barHeight = parseFloat(getComputedStyle(document.documentElement)
            .getPropertyValue('--topbar-h')) || 42;
        return {
            c: Math.round((parseFloat(el.style.left) - 24) / 104),
            r: Math.round((parseFloat(el.style.top) - barHeight - 16) / 108),
        };
    }""")


def wait_for_remote_positions(page, token: str, app_ids: list[str]) -> None:
    expected = {app_id: cell_for(page, app_id) for app_id in app_ids}
    page.wait_for_function(
        """async ({token, expected}) => {
        const response = await fetch('/api/packages/desktop/layout', {
            headers: { Authorization: `Bearer ${token}` },
        });
        if (!response.ok) return false;
        const layout = await response.json();
        return Object.entries(expected).every(([id, cell]) =>
            layout.positions?.[id]?.c === cell.c && layout.positions?.[id]?.r === cell.r);
    }""",
        arg={"token": token, "expected": expected},
        timeout=15000,
    )


def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    token = _create_token("admin", "admin", "admin")
    # #725: seed an installed package with a manifest category so the drawer
    # auto-categories render it and /desktop-icons exposes `category`.
    pkg_root = Path(DATA) / "packages"
    (pkg_root / "apps" / "test-media-pkg").mkdir(parents=True, exist_ok=True)
    (pkg_root / "installed.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "test-media-pkg",
                        "name": "Test Media",
                        "version": "1.0.0",
                        "category": "media",
                        "ui": {"entry": "index.html", "title": "Test Media"},
                        "runtime": "static",
                        "source": "local",
                        "trust": "signed",
                    }
                ]
            }
        )
    )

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

        # ── #725 API level: category exposure + layout field round-trip ──
        def api(method: str, path: str, body=None):
            req = urllib.request.Request(
                base + path,
                method=method,
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                data=json.dumps(body).encode() if body is not None else None,
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read() or b"null")
            except urllib.error.HTTPError as exc:
                return exc.code, None

        status, icons = api("GET", "/api/packages/desktop-icons")
        seeded = [i for i in (icons or []) if i.get("id") == "test-media-pkg"]
        check(
            "desktop-icons exposes the manifest category",
            bool(seeded) and seeded[0].get("category") == "media",
            str(icons)[:200],
        )

        status, _ = api("POST", "/api/packages/desktop/layout", {"order": ["overview"], "visible": []})
        check("legacy POST without #725 fields is accepted", status == 200, str(status))
        status, data = api("GET", "/api/packages/desktop/layout")
        ok = (
            status == 200
            and (data or {}).get("favorites") == []
            and (data or {}).get("drawer_order") == []
            and (data or {}).get("hidden") == []
        )
        check("GET defaults #725 fields to [] for a legacy store", ok, str(data)[:200])

        status, _ = api(
            "POST",
            "/api/packages/desktop/layout",
            {
                "order": ["overview"],
                "visible": [],
                "favorites": ["files"],
                "drawer_order": ["storage", "overview"],
                "hidden": ["terminal"],
            },
        )
        check("POST with #725 fields is accepted", status == 200, str(status))
        status, data = api("GET", "/api/packages/desktop/layout")
        ok = (
            status == 200
            and (data or {}).get("favorites") == ["files"]
            and (data or {}).get("drawer_order") == ["storage", "overview"]
            and (data or {}).get("hidden") == ["terminal"]
        )
        check("layout round-trips favorites/drawer_order/hidden", ok, str(data)[:200])

        # Reset to a clean drawer state for the UI flow below.
        api("POST", "/api/packages/desktop/layout", {"order": ["overview"], "visible": []})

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
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
            page.goto(base)
            page.wait_for_selector("#desktopIcons", timeout=20000)
            page.wait_for_selector('[data-testid="desktop-icon-trash"]', timeout=20000)
            page.wait_for_function(
                "document.body._dropBound === true && document.getElementById('desktopIcons')._reorderAttached === true"
            )

            target = {"c": 3, "r": 2}
            drop_from_drawer(page, "overview", target["c"], target["r"])
            overview = page.locator('[data-testid="desktop-icon-overview"]')
            overview.wait_for(state="visible", timeout=10000)
            overview_cell = cell_for(page, "overview")
            check("drawer drop places the app under the pointer", overview_cell == target, str(overview_cell))

            drop_from_drawer(page, "storage", target["c"], target["r"])
            storage = page.locator('[data-testid="desktop-icon-storage"]')
            storage.wait_for(state="visible", timeout=10000)
            storage_cell = cell_for(page, "storage")
            check("occupied cells do not overlap", storage_cell != overview_cell, str(storage_cell))

            drop_pinned_icon(page, "overview", storage_cell["c"], storage_cell["r"])
            moved_overview = cell_for(page, "overview")
            check("pinned icons move to the requested free cell", moved_overview != storage_cell, str(moved_overview))

            wait_for_remote_positions(page, token, ["overview", "storage"])
            before_reload = {
                "overview": cell_for(page, "overview"),
                "storage": cell_for(page, "storage"),
            }
            page.reload()
            page.locator('[data-testid="desktop-icon-overview"]').wait_for(state="visible", timeout=20000)
            page.locator('[data-testid="desktop-icon-storage"]').wait_for(state="visible", timeout=20000)
            after_reload = {
                "overview": cell_for(page, "overview"),
                "storage": cell_for(page, "storage"),
            }
            check("positions persist after reload", after_reload == before_reload, str(after_reload))

            # #467: keyboard access — icons are role=button/tabindex=0 and
            # Enter/Space opens them; the skip link is a visible focus stop.
            icon_attrs = overview.evaluate("el => [el.getAttribute('role'), el.getAttribute('tabindex')]")
            check("desktop icon exposes role=button tabindex=0", icon_attrs == ["button", "0"], str(icon_attrs))
            overview.focus()
            page.keyboard.press("Enter")
            try:
                page.wait_for_selector('[data-testid="window-overview"]', timeout=5000)
                check("Enter on a focused icon opens the app", True)
            except Exception:
                check("Enter on a focused icon opens the app", False, "window-overview never appeared")
            page.evaluate("""() => {
                const w = document.querySelector('[data-testid="window-overview"] .win-btn-close');
                if (w) w.click();
            }""")
            page.wait_for_timeout(400)
            storage.focus()
            page.keyboard.press(" ")
            try:
                page.wait_for_selector('[data-testid="window-storage"]', timeout=5000)
                check("Space on a focused icon opens the app", True)
            except Exception:
                check("Space on a focused icon opens the app", False, "window-storage never appeared")
            skip = page.locator(".skip-link")
            check("skip link present in index.html", skip.count() == 1, str(skip.count()))
            skip.focus()
            check("skip link visible on focus", skip.is_visible())

            # Close the windows the keyboard test opened so the context-menu
            # check below gets a clean desktop (no overlay intercepting clicks).
            page.evaluate("""() => {
                document.querySelectorAll('.app-window .win-btn-close').forEach(b => b.click());
            }""")
            page.wait_for_timeout(600)

            # The Trash shortcut sits in the bottom-right corner; its context
            # menu must flip/clamp instead of running off the viewport.
            page.set_viewport_size({"width": 760, "height": 600})
            page.wait_for_timeout(300)
            page.locator('[data-testid="desktop-icon-trash"]').click(button="right")
            menu = page.locator('[data-testid="icon-ctx-trash"]')
            menu.wait_for(timeout=5000)
            box = menu.bounding_box()
            inside = (
                bool(box)
                and box["x"] >= 7.5
                and box["y"] >= 7.5
                and box["x"] + box["width"] <= 760.5
                and box["y"] + box["height"] <= 600.5
            )
            check("desktop context menu stays inside the viewport", inside, str(box))

            # ── #725 UI: categories, favorites, hide/restore, reorder ──
            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(200)
            page.click("#topbar-app-drawer-btn")
            page.wait_for_selector('[data-testid="drawer-item-pkg-test-media-pkg"]', timeout=8000)
            check("installed package shows in the drawer", True)
            sections = page.evaluate(
                """() => [...document.querySelectorAll('[data-testid^="drawer-section-"]')]
                       .map(e => e.getAttribute('data-testid'))"""
            )
            check(
                "drawer renders category sections",
                "drawer-section-system" in sections and "drawer-section-storage" in sections,
                str(sections),
            )
            check(
                "package lands under its manifest category (media)", "drawer-section-media" in sections, str(sections)
            )

            # Favorites via the context menu.
            page.locator('[data-testid="drawer-item-overview"]').click(button="right")
            page.wait_for_selector('[data-testid="drawer-ctx-overview-fav"]', timeout=5000)
            page.click('[data-testid="drawer-ctx-overview-fav"]')
            page.wait_for_selector('[data-testid="drawer-section-favorites"]', timeout=5000)
            check("context menu adds the app to Favorites", True)
            star = page.locator('[data-testid="drawer-item-overview"] .drawer-fav-star')
            check("favorite item shows a star badge", star.count() >= 1, str(star.count()))

            def layout_field(field: str):
                return page.evaluate(
                    """async (field) => {
                        const r = await fetch('/api/packages/desktop/layout',
                            {headers: {'Authorization': 'Bearer ' + localStorage.getItem('token')}});
                        if (!r.ok) return null;
                        return (await r.json())[field];
                    }""",
                    field,
                )

            fav_ok = False
            seq = []
            for _ in range(32):  # server sync is queued — poll up to ~8 s
                if "overview" in (layout_field("favorites") or []):
                    fav_ok = True
                    break
                page.wait_for_timeout(250)
            check("favorite persists to the server", fav_ok)

            # Hide / restore.
            page.locator('[data-testid="drawer-item-services"]').click(button="right")
            page.wait_for_selector('[data-testid="drawer-ctx-services-hide"]', timeout=5000)
            page.click('[data-testid="drawer-ctx-services-hide"]')
            page.wait_for_timeout(400)
            check(
                "hide removes the app from the drawer grid",
                page.locator('[data-testid="drawer-item-services"]').count() == 0,
            )
            hidden_head = page.locator('[data-testid="drawer-section-hidden"]')
            check("hidden section header appears", hidden_head.count() == 1, str(hidden_head.count()))
            hidden_head.click()
            page.wait_for_selector('[data-testid="drawer-item-services"]', timeout=5000)
            check("hidden section expands to reveal the app", True)
            page.locator('[data-testid="drawer-item-services"]').click(button="right")
            page.wait_for_selector('[data-testid="drawer-ctx-services-restore"]', timeout=5000)
            page.click('[data-testid="drawer-ctx-services-restore"]')
            page.wait_for_timeout(400)
            check("restore brings the app back", page.locator('[data-testid="drawer-item-services"]').count() >= 1)

            # Reorder via the drag handle (synthetic DnD, same style as the
            # desktop drop helpers): storage → before overview.
            page.evaluate(
                """() => {
                    const src = document.querySelector('[data-testid="drawer-item-storage"]');
                    const dst = document.querySelector('[data-testid="drawer-item-overview"]');
                    if (!src || !dst) throw new Error('drawer items missing');
                    const handle = src.querySelector('.drawer-reorder-handle');
                    handle.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                    const transfer = new DataTransfer();
                    src.dispatchEvent(new DragEvent('dragstart', {bubbles: true, cancelable: true, dataTransfer: transfer}));
                    const rect = dst.getBoundingClientRect();
                    const opts = {bubbles: true, cancelable: true, clientX: rect.left + 2,
                                  clientY: rect.top + rect.height / 2, dataTransfer: transfer};
                    dst.dispatchEvent(new DragEvent('dragover', opts));
                    dst.dispatchEvent(new DragEvent('drop', opts));
                    src.dispatchEvent(new DragEvent('dragend', {bubbles: true, cancelable: true, dataTransfer: transfer}));
                }"""
            )
            order_ok = False
            for _ in range(32):
                seq = layout_field("drawer_order") or []
                if "storage" in seq and "overview" in seq and seq.index("storage") < seq.index("overview"):
                    order_ok = True
                    break
                page.wait_for_timeout(250)
            check("handle drag-reorder persists drawer_order", order_ok, str(seq))

            check("no page errors", not errors, "; ".join(errors[:3]))
            browser.close()

        return 1 if FAILURES else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
