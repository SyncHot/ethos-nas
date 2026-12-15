"""Playwright regression — Files app opens cleanly for non-admin accounts (#91).

Non-admins are path-scoped to their own home (+ /mnt, /media); the Files app used
to initialise every window at ``/`` and offer a "Root" sidebar shortcut, so a
non-admin hit a 403 error wall on every open. The fix starts non-admin windows at
their resolved home (``/api/files/search-roots`` → ``pwd.getpwnam`` home, with a
``/home/<username>`` JWT fallback) and hides the Root shortcut. Note that bare
``/home`` is ALSO out of scope for non-admins — it 403s the same way ``/`` does.

Flow: admin creates a temporary non-admin user via the API → fresh browser logs in
as that user → Files opens directly in ``/home/<temp-user>`` with rows rendered,
zero 4xx on ``/api/files*`` and no Root entry in the sidebar → the temp user is
deleted again.

Run:  .venv/bin/python tests/test_files_nonadmin_path.py
"""

import json
import os
import secrets
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


import sys

from playwright.sync_api import sync_playwright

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

    # --- temporary non-admin user -------------------------------------------------
    uname = "fmna" + str(int(time.time()))[-7:]
    upass = "Tm9" + secrets.token_hex(6) + "!a"  # strong, policy-safe
    status, body = _api("POST", "/api/users", {"username": uname, "password": upass, "role": "user"}, token=admin_token)
    if status not in (200, 201):
        print(f"  [FAIL] could not create temp user {uname} ({status}: {body})")
        return 1
    print(f"  created temp non-admin user '{uname}'")

    client_errors = []
    listing_paths = []  # path= query of every successful GET /api/files?… listing
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()

            def _on_response(resp):
                if "/api/files" in resp.url and 400 <= resp.status < 500:
                    client_errors.append(f"{resp.status} {resp.url}")
                elif "/api/files?" in resp.url and resp.status == 200:
                    q = parse_qs(urlparse(resp.url).query)
                    listing_paths.append((q.get("path") or [""])[0])

            page.on("response", _on_response)

            # --- login as the temp non-admin --------------------------------------
            page.goto(BASE, wait_until="domcontentloaded")
            page.wait_for_selector("#loginOverlay", state="visible", timeout=15000)
            page.fill('[data-testid="login-username"]', uname)
            page.fill('[data-testid="login-password"]', upass)
            page.click('[data-testid="login-submit"]')

            # overlay must disappear (successful login)
            try:
                page.wait_for_selector("#loginOverlay", state="hidden", timeout=20000)
                check("temp non-admin can log in", True)
            except Exception as exc:  # noqa: BLE001
                check("temp non-admin can log in", False, str(exc)[:160])
                browser.close()
                raise SystemExit(_report(failures))

            # --- open Files --------------------------------------------------------
            # The drawer item id is not stable across shells; call the global opener
            # once the shell has finished booting. CSP forbids string predicates in
            # wait_for_function (unsafe-eval) — poll with evaluate instead, the fix
            # the test-vm-portability skill prescribes for exactly this EvalError.
            deadline = time.time() + 20
            booted = False
            while time.time() < deadline:
                if page.evaluate("() => typeof window.openApp === 'function'"):
                    booted = True
                    break
                page.wait_for_timeout(250)
            if not booted:
                check("shell booted (window.openApp available)", False, "timeout after 20 s")
                browser.close()
                raise SystemExit(_report(failures))
            page.evaluate("window.openApp('files')")
            page.wait_for_selector(".fm-window, .fm-container", timeout=15000)

            # Wait for the Quick Access sidebar section — it is populated only by
            # fmRenderSidebar, which runs after the first listing succeeded, so this
            # orders every assertion below after the listing response. (A generic
            # .fm-sidebar-item wait races: the Favorites/Shared sections render
            # "Loading…" placeholders synchronously at window init.)
            try:
                page.wait_for_selector(".fm-sidebar-favorites .fm-sidebar-item", timeout=15000)
                check("Files window renders (sidebar present)", True)
            except Exception as exc:  # noqa: BLE001
                check("Files window renders (sidebar present)", False, str(exc)[:160])

            body_text = page.inner_text("body")
            check("no 'Access denied' error wall", "Access denied" not in body_text)

            # Root quick-access must be hidden for non-admins (#91)
            sidebar = page.inner_text(".fm-sidebar") if page.locator(".fm-sidebar").count() else ""
            check("sidebar has no Root shortcut", "Root" not in sidebar.split("\n"))

            # The very first listing must land directly in the user's own home —
            # neither '/' nor bare '/home' is in a non-admin's scope (both 403).
            expected_home = f"/home/{uname}"
            check(
                "opens directly in own home (no 403 first)",
                listing_paths[:1] == [expected_home],
                f"first listings: {listing_paths[:3]}",
            )

            # give the app a moment, then assert zero client errors on /api/files*
            page.wait_for_timeout(2500)
            check("zero 4xx on /api/files*", not client_errors, "; ".join(client_errors[:3]))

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
