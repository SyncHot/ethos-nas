"""Playwright regression — USB long actions report through core/progress.js (#272).

Format/Partition/Initialize/Relabel run `mkfs`/`parted` synchronously on the
backend, so the POST can block for tens of seconds. The frontend used to give
zero feedback until the response landed; now every USB mutation is wrapped in
``startTask`` (testIdPrefix ``usb-op``) and finished as done/failed.

The QA VM has no pendrive, so the test mocks the device list and the format
POST via Playwright route interception:

1. GET ``/api/storage/usb`` → one fake drive with one partition (Format button
   renders with its existing testid ``usb-format-<name>``).
2. POST ``/api/storage/usb/format`` → fulfillment deferred, so the test can
   assert a *running* ``usb-op-item`` row exists while the request is in flight,
   then fulfill 200 and assert the row flips to ``is-done``.
3. A second format run fulfills 500 → the row must flip to ``is-failed``
   (no silent failure).

Run: .venv/bin/python tests/test_storage_usb_progress_ui.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


from playwright.sync_api import sync_playwright  # noqa: E402

# Portability: honour ETHOS_TEST_BASE like every other suite — hardcoding :9000
# would run this against production on the QA VM.
BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
ADMIN = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
ADMIN_PASS = _require_test_password()

FAKE_USB = {
    "usb_devices": [
        {
            "device": "/dev/sdz",
            "name": "sdz",
            "label": "QAUSB",
            "model": "QA Mock Drive",
            "size_bytes": 8_000_000_000,
            "partitions": [
                {
                    "name": "sdz1",
                    "device": "/dev/sdz1",
                    "label": "QADATA",
                    "fstype": "ext4",
                    "size_bytes": 8_000_000_000,
                    "mountable": True,
                    "mounted": False,
                    "managed": False,
                    "last_mountpoint": "",
                }
            ],
        }
    ],
    "supported_filesystems": [
        {"name": "ext4", "value": "ext4"},
        {"name": "vfat", "value": "vfat"},
    ],
    # Simulates a host updated without xfsprogs/btrfs-progs (#402): the UI
    # must explain the gap instead of hiding those filesystems silently.
    "missing_filesystems": [
        {"value": "xfs", "tool": "mkfs.xfs", "apt": "xfsprogs"},
        {"value": "btrfs", "tool": "btrfs", "apt": "btrfs-progs"},
    ],
}


def _api(method: str, path: str, body=None, token: str = ""):
    """Minimal JSON API call; returns (status, parsed-body-or-None)."""
    req = urllib.request.Request(BASE + path, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=15) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, None


def _open_storage(page):
    """Boot the shell (CSP forbids string predicates in wait_for_function —
    poll with evaluate, per the test-vm-portability skill) and open Storage."""
    deadline = time.time() + 20
    booted = False
    while time.time() < deadline:
        if page.evaluate("() => typeof window.openApp === 'function'"):
            booted = True
            break
        page.wait_for_timeout(250)
    if not booted:
        return False
    page.evaluate("window.openApp('storage')")
    try:
        page.wait_for_selector('[data-testid="storage-shell"]', timeout=15000)
        return True
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    failures = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    # --- admin login via the API (sanity; the browser logs in through the UI) --
    status, body = _api("POST", "/api/auth/login", {"username": ADMIN, "password": ADMIN_PASS})
    if status != 200 or not isinstance(body, dict) or not body.get("token"):
        print(f"  [FAIL] admin login failed ({status})")
        return 1

    held_formats = []  # deferred format POST routes, fulfilled by the test
    fail_next = {"value": False}

    def _route_format(route):
        if fail_next["value"]:
            route.fulfill(
                status=500, content_type="application/json", body=json.dumps({"detail": "mkfs failed (simulated)"})
            )
            return
        held_formats.append(route)  # keep the request pending until asserted

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()

        # Triage aid: surface JS errors and every USB API call when a check fails.
        _js_errors = []
        _usb_calls = []
        page.on("pageerror", lambda exc: _js_errors.append(str(exc)[:200]))

        def _on_req(req):
            if "/api/storage/usb" in req.url:
                _usb_calls.append(f"{req.method} {req.url}")

        page.on("request", _on_req)

        # Mock the USB device list and intercept the format POST — nothing real
        # is touched (the QA VM has no pendrive anyway).
        page.route(
            "**/api/storage/usb",
            lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(FAKE_USB)),
        )
        page.route("**/api/storage/usb/format", _route_format)

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector("#loginOverlay", state="visible", timeout=15000)
        page.fill('[data-testid="login-username"]', ADMIN)
        page.fill('[data-testid="login-password"]', ADMIN_PASS)
        page.click('[data-testid="login-submit"]')
        try:
            page.wait_for_selector("#loginOverlay", state="hidden", timeout=20000)
            check("admin can log in", True)
        except Exception as exc:  # noqa: BLE001
            check("admin can log in", False, str(exc)[:160])

        if not _open_storage(page):
            check("Storage opens for admin", False, "shell did not boot")
            browser.close()
            return _report(failures)
        check("Storage opens for admin", True)

        page.click('[data-testid="storage-tab-usb"]')
        try:
            # Existing action testids still render against the mocked device list.
            page.wait_for_selector('[data-testid="usb-format-sdz1"]', timeout=10000)
            check("USB action testid usb-format-sdz1 renders", True)
        except Exception as exc:  # noqa: BLE001
            check("USB action testid usb-format-sdz1 renders", False, str(exc)[:160])
            browser.close()
            return _report(failures)

        # --- #402: missing mkfs tools are explained, not silently hidden ------
        try:
            page.wait_for_selector('[data-testid="storage-usb-missing-fs-hint"]', timeout=8000)
            hint_text = page.inner_text('[data-testid="storage-usb-missing-fs-hint"]')
            check(
                "missing-filesystem hint renders for admin",
                "xfsprogs" in hint_text and "btrfs-progs" in hint_text,
                hint_text[:160],
            )
        except Exception as exc:  # noqa: BLE001
            check("missing-filesystem hint renders for admin", False, str(exc)[:160])

        # The format picker lists the unavailable filesystems as disabled options.
        page.click('[data-testid="usb-format-sdz1"]')
        page.wait_for_selector('[data-testid="modal-form-ok"]', timeout=8000)
        try:
            disabled = page.eval_on_selector_all(
                'select[name="fstype"] option[disabled]',
                "(opts) => opts.map((o) => o.value)",
            )
            check(
                "format dialog disables unavailable filesystems",
                set(disabled) >= {"xfs", "btrfs"},
                str(disabled),
            )
        except Exception as exc:  # noqa: BLE001
            check("format dialog disables unavailable filesystems", False, str(exc)[:160])
        page.click('[data-testid="modal-form-cancel"]')
        page.wait_for_selector('[data-testid="modal-form-ok"]', state="detached", timeout=8000)

        # --- running state: task row exists while the POST is in flight --------
        page.click('[data-testid="usb-format-sdz1"]')
        page.wait_for_selector('[data-testid="modal-form-ok"]', timeout=8000)
        page.click('[data-testid="modal-form-ok"]')
        try:
            page.wait_for_selector('[data-testid="usb-op-item"]', timeout=8000)
            row_cls = page.get_attribute('[data-testid="usb-op-item"]', "class") or ""
            check(
                "startTask row appears while format POST is pending",
                "is-done" not in row_cls and "is-failed" not in row_cls,
                row_cls,
            )
        except Exception as exc:  # noqa: BLE001
            check("startTask row appears while format POST is pending", False, str(exc)[:160])

        # --- done state: fulfilling the POST flips the row to done -------------
        if not held_formats:
            check("format POST was intercepted", False, f"usb_calls={_usb_calls}")
        if held_formats:
            held_formats[-1].fulfill(status=200, content_type="application/json", body="{}")
        try:
            # state='attached': an idle panel collapses finished rows until the
            # user expands it — the task *state* is what this regression pins.
            page.wait_for_selector('[data-testid="usb-op-item"].is-done', timeout=8000, state="attached")
            check("task row flips to done on success", True)
        except Exception as exc:  # noqa: BLE001
            check("task row flips to done on success", False, str(exc)[:160])

        # --- failed state: a 500 ends the task failed (no silent failure) ------
        fail_next["value"] = True
        page.click('[data-testid="usb-format-sdz1"]')
        page.wait_for_selector('[data-testid="modal-form-ok"]', timeout=8000)
        page.click('[data-testid="modal-form-ok"]')
        try:
            page.wait_for_selector('[data-testid="usb-op-item"].is-failed', timeout=8000, state="attached")
            check("task row flips to failed on error", True)
        except Exception as exc:  # noqa: BLE001
            check("task row flips to failed on error", False, str(exc)[:160])

        if _js_errors:
            print(f"  [info] page JS errors: {_js_errors[:3]}")
        ctx.close()
        browser.close()

    return _report(failures)


def _report(failures) -> int:
    if failures:
        print(f"\nFAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
