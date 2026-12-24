"""Playwright regression — Storage UI is role-aware for non-admin accounts (#271).

The Storage app is intentionally available to every logged-in user (disk/partition/USB
metadata reads are open GETs), but every USB mutation and the whole snapshots surface
is ``require_admin`` on the backend. The UI used to render the destructive USB action
buttons and the Snapshots tab for everyone, so a non-admin ended in 403 toasts or a
raw error card. The fix hides the USB action buttons for non-admins (``isAdmin()`` in
``apps/storage.js``) and shows the Users-tab pattern "Admin access required" message
in the Snapshots tab instead of firing an admin-gated request.

Flow: admin creates a temporary non-admin user via the API → fresh browser logs in as
that user → Storage opens, USB tab has zero action buttons, Snapshots tab shows the
friendly message and zero 4xx responses land on ``/api/storage*`` → an admin session
regression-checks that the Snapshots tab still loads normally → the temp user is
deleted again.

Run: .venv/bin/python tests/test_storage_ui_nonadmin.py
"""

import json
import os
import secrets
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

    # --- admin login via the API -------------------------------------------------
    status, body = _api("POST", "/api/auth/login", {"username": ADMIN, "password": ADMIN_PASS})
    if status != 200 or not isinstance(body, dict) or not body.get("token"):
        print(f"  [FAIL] admin login failed ({status})")
        return 1
    admin_token = body["token"]

    # Does this host actually miss any mkfs tool? (#402) The hint is admin-only;
    # when nothing is missing the negative check below is trivially satisfied.
    status, usb_body = _api("GET", "/api/storage/usb", token=admin_token)
    missing_fs = usb_body.get("missing_filesystems") if isinstance(usb_body, dict) else None
    if not isinstance(missing_fs, list):
        print(f"  [FAIL] GET /api/storage/usb missing missing_filesystems ({status})")
        return 1
    print(f"  host missing filesystems: {[m.get('value') for m in missing_fs]}")

    # --- temporary non-admin user -------------------------------------------------
    uname = "stna" + str(int(time.time()))[-7:]
    upass = "Stna" + secrets.token_hex(6) + "!a"  # strong, policy-safe
    status, body = _api("POST", "/api/users", {"username": uname, "password": upass, "role": "user"}, token=admin_token)
    if status not in (200, 201):
        print(f"  [FAIL] could not create temp user {uname} ({status}: {body})")
        return 1
    print(f"  created temp non-admin user '{uname}'")

    storage_client_errors = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)

            # --- non-admin session ---------------------------------------------------
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()

            def _on_response(resp):
                if "/api/storage" in resp.url and 400 <= resp.status < 500:
                    storage_client_errors.append(f"{resp.status} {resp.url}")

            page.on("response", _on_response)

            page.goto(BASE, wait_until="domcontentloaded")
            page.wait_for_selector("#loginOverlay", state="visible", timeout=15000)
            page.fill('[data-testid="login-username"]', uname)
            page.fill('[data-testid="login-password"]', upass)
            page.click('[data-testid="login-submit"]')
            try:
                page.wait_for_selector("#loginOverlay", state="hidden", timeout=20000)
                check("temp non-admin can log in", True)
            except Exception as exc:  # noqa: BLE001
                check("temp non-admin can log in", False, str(exc)[:160])

            if _open_storage(page):
                check("Storage opens for non-admin", True)

                # USB tab: read-only metadata, zero action buttons (#271)
                page.click('[data-testid="storage-tab-usb"]')
                page.wait_for_timeout(1200)
                action_buttons = page.locator('[data-class^="usb-"]').count()
                check("USB tab shows no admin action buttons", action_buttons == 0, f"found {action_buttons}")

                # #402: the missing-filesystem hint is admin-only — a non-admin
                # must never see it (it reveals host package gaps).
                hint_count = page.locator('[data-testid="storage-usb-missing-fs-hint"]').count()
                check(
                    "non-admin does not see the missing-filesystem hint",
                    hint_count == 0,
                    f"found {hint_count}",
                )

                # Snapshots tab: friendly message instead of a raw 403 card (#271)
                page.click('[data-testid="storage-tab-snapshots"]')
                try:
                    page.wait_for_selector("text=Admin access required", timeout=8000)
                    check("Snapshots tab shows 'Admin access required'", True)
                except Exception as exc:  # noqa: BLE001
                    check("Snapshots tab shows 'Admin access required'", False, str(exc)[:160])

                page.wait_for_timeout(800)
                check(
                    "zero 4xx on /api/storage* for non-admin",
                    not storage_client_errors,
                    "; ".join(storage_client_errors[:3]),
                )
            else:
                check("Storage opens for non-admin", False, "shell did not boot")

            ctx.close()

            # --- admin regression: Snapshots still loads normally ---------------------
            actx = browser.new_context(viewport={"width": 1280, "height": 800})
            apage = actx.new_page()
            apage.goto(BASE, wait_until="domcontentloaded")
            apage.wait_for_selector("#loginOverlay", state="visible", timeout=15000)
            apage.fill('[data-testid="login-username"]', ADMIN)
            apage.fill('[data-testid="login-password"]', ADMIN_PASS)
            apage.click('[data-testid="login-submit"]')
            try:
                apage.wait_for_selector("#loginOverlay", state="hidden", timeout=20000)
            except Exception:  # noqa: BLE001 — admin login failure surfaces in the checks below
                pass
            if _open_storage(apage):
                apage.click('[data-testid="storage-tab-snapshots"]')
                apage.wait_for_timeout(2500)
                body_text = apage.inner_text("body")
                check("admin Snapshots tab has no 'Admin access required'", "Admin access required" not in body_text)
            else:
                check("Storage opens for admin", False, "shell did not boot")
            actx.close()

            browser.close()
    finally:
        status, _ = _api("DELETE", f"/api/users/{uname}", token=admin_token)
        print(f"  cleanup: deleted temp user '{uname}' ({status})")

    return _report(failures)


def _report(failures) -> int:
    if failures:
        print(f"\nFAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
