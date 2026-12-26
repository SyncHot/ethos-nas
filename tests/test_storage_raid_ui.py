"""Playwright regression — Storage RAID panel UI (#517, backend #516).

The Storage app gains an admin-only RAID section: arrays list with per-member
health (mdstat roles + ``mdadm --detail`` via GET /api/storage/raid/{md}), a
RAID1 create flow (pick ≥2 free detected disks) and stop-with-confirm. Create
and stop run through the ethos-raid root helper synchronously, so both are
wrapped in ``startTask`` (testIdPrefix ``raid-op``) — the same progress pattern
as the USB mutations (#272). Degradation notifications stay server-side
(``raid_service.check_degradation`` → ``emit_event``); this panel must never
build its own toast.

The QA VM has no md arrays, so every RAID endpoint is mocked via Playwright
route interception:

1. GET ``/api/smart/raid`` → one degraded array md0 (members sdb1 active,
   sdc1 faulty).
2. GET ``/api/storage/disks`` → sdb/sdc (array members) + sdd/sde (free).
3. GET ``/api/storage/raid/md0`` → detail with per-member health table.
4. POST ``/api/storage/raid`` and ``/api/storage/raid/stop`` → deferred, so the
   test can assert a *running* ``raid-op-item`` row while in flight, then flip
   it to ``is-done``.
5. A temporary non-admin user must not see the RAID rail section at all.

Run: .venv/bin/python tests/test_storage_raid_ui.py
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

FAKE_RAID_STATUS = {
    "mdadm_installed": True,
    "mdstat_available": True,
    "total": 1,
    "arrays": [
        {
            "name": "md0",
            "level": "raid1",
            "state": "active",
            "degraded": True,
            "size_bytes": 4_000_000_000,
            "blocks": 4_000_000,
            "active_disks": 1,
            "total_disks": 2,
            "members": [
                {"device": "/dev/sdb1", "slot": 0, "role": "active"},
                {"device": "/dev/sdc1", "slot": 1, "role": "faulty"},
            ],
        }
    ],
}

FAKE_DISKS = {
    "total": 4,
    "disks": [
        {
            "name": "/dev/sdb",
            "model": "QA Member A",
            "size_bytes": 4_000_000_000,
            "size_human": "4.0 GB",
            "transport": "sata",
            "rotational": True,
            "filesystem": "",
            "mountpoint": "",
            "label": "",
            "partitions": 1,
        },
        {
            "name": "/dev/sdc",
            "model": "QA Member B",
            "size_bytes": 4_000_000_000,
            "size_human": "4.0 GB",
            "transport": "sata",
            "rotational": True,
            "filesystem": "",
            "mountpoint": "",
            "label": "",
            "partitions": 1,
        },
        {
            "name": "/dev/sdd",
            "model": "QA Free C",
            "size_bytes": 8_000_000_000,
            "size_human": "8.0 GB",
            "transport": "sata",
            "rotational": True,
            "filesystem": "",
            "mountpoint": "",
            "label": "",
            "partitions": 0,
        },
        {
            "name": "/dev/sde",
            "model": "QA Free D",
            "size_bytes": 8_000_000_000,
            "size_human": "8.0 GB",
            "transport": "sata",
            "rotational": True,
            "filesystem": "",
            "mountpoint": "",
            "label": "",
            "partitions": 0,
        },
    ],
}

FAKE_RAID_DETAIL = {
    "md": "/dev/md0",
    "state": "active",
    "level": "raid1",
    "members": [
        {
            "number": 0,
            "major": 8,
            "minor": 17,
            "raid_device": 0,
            "state": "active sync",
            "device": "/dev/sdb1",
            "healthy": True,
        },
        {
            "number": 1,
            "major": 8,
            "minor": 33,
            "raid_device": 1,
            "state": "faulty removed",
            "device": "/dev/sdc1",
            "healthy": False,
        },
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


def _login(page, username, password):
    page.goto(BASE, wait_until="domcontentloaded")
    page.wait_for_selector("#loginOverlay", state="visible", timeout=15000)
    page.fill('[data-testid="login-username"]', username)
    page.fill('[data-testid="login-password"]', password)
    page.click('[data-testid="login-submit"]')
    page.wait_for_selector("#loginOverlay", state="hidden", timeout=20000)


def _dismiss_modal(page):
    """Close any open modal so a failed step cannot block later clicks."""
    try:
        cancel = page.query_selector('[data-testid="modal-form-cancel"], [data-testid="ethos-modal-cancel"]')
        if cancel and cancel.is_visible():
            cancel.click()
            page.wait_for_timeout(300)
    except Exception:  # noqa: BLE001 — best effort
        pass


def main() -> int:
    failures = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok else ""))
        if not ok:
            failures.append(name)

    # --- admin login via the API (sanity; the browser logs in through the UI) --
    status, body = _api("POST", "/api/auth/login", {"username": ADMIN, "password": ADMIN_PASS})
    if status != 200 or not isinstance(body, dict) or not body.get("token"):
        print(f"  [FAIL] admin login failed ({status})")
        return 1
    admin_token = body["token"]

    # --- temporary non-admin user (RAID section must stay hidden from them) ---
    uname = "straid" + str(int(time.time()))[-7:]
    upass = "Straid" + secrets.token_hex(6) + "!a"  # strong, policy-safe
    status, body = _api("POST", "/api/users", {"username": uname, "password": upass, "role": "user"}, token=admin_token)
    if status not in (200, 201):
        print(f"  [FAIL] could not create temp user {uname} ({status}: {body})")
        return 1
    print(f"  created temp non-admin user '{uname}'")

    held_create = []  # deferred POST /api/storage/raid routes
    held_stop = []  # deferred POST /api/storage/raid/stop routes

    def _route_create(route):
        held_create.append(route)

    def _route_stop(route):
        held_stop.append(route)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()

            _js_errors = []
            page.on("pageerror", lambda exc: _js_errors.append(str(exc)[:200]))

            # Mock every RAID surface — nothing real is touched (the QA VM has
            # no md arrays and the ethos-raid helper must never run here).
            page.route(
                "**/api/smart/raid",
                lambda route: route.fulfill(
                    status=200, content_type="application/json", body=json.dumps(FAKE_RAID_STATUS)
                ),
            )
            page.route(
                "**/api/storage/disks",
                lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(FAKE_DISKS)),
            )
            page.route(
                "**/api/storage/raid/md0",
                lambda route: route.fulfill(
                    status=200, content_type="application/json", body=json.dumps(FAKE_RAID_DETAIL)
                ),
            )
            page.route("**/api/storage/raid", _route_create)
            page.route("**/api/storage/raid/stop", _route_stop)

            try:
                _login(page, ADMIN, ADMIN_PASS)
                check("admin can log in", True)
            except Exception as exc:  # noqa: BLE001
                check("admin can log in", False, str(exc)[:160])
                browser.close()
                return _report(failures)

            if not _open_storage(page):
                check("Storage opens for admin", False, "shell did not boot")
                browser.close()
                return _report(failures)
            check("Storage opens for admin", True)

            # --- RAID rail section is visible to admins ------------------------
            try:
                page.wait_for_selector('[data-testid="storage-tab-raid"]', timeout=8000)
                check("RAID rail section renders for admin", True)
            except Exception as exc:  # noqa: BLE001
                check("RAID rail section renders for admin", False, str(exc)[:160])
                browser.close()
                return _report(failures)

            page.click('[data-testid="storage-tab-raid"]')

            # --- arrays list + per-member health from mdstat --------------------
            try:
                page.wait_for_selector('[data-testid="storage-raid-md0"]', timeout=10000)
                status_text = page.inner_text('[data-testid="storage-raid-status-md0"]')
                check("degraded array renders with Degraded tag", "Degraded" in status_text, status_text)
                faulty_cls = page.get_attribute('[data-testid="storage-raid-member-md0-/dev/sdc1"]', "class") or ""
                check("faulty member tagged is-bad", "is-bad" in faulty_cls, faulty_cls)
                active_cls = page.get_attribute('[data-testid="storage-raid-member-md0-/dev/sdb1"]', "class") or ""
                check("active member not flagged bad", "is-bad" not in active_cls, active_cls)
            except Exception as exc:  # noqa: BLE001
                check("arrays list + per-member health render", False, str(exc)[:160])

            # --- member health detail via GET /api/storage/raid/md0 -------------
            try:
                page.click('[data-testid="storage-raid-detailbtn-md0"]')
                page.wait_for_selector('[data-testid="storage-raid-state-md0"]', timeout=8000)
                healthy_cls = (
                    page.get_attribute('[data-testid="storage-raid-memberhealth-md0-/dev/sdb1"]', "class") or ""
                )
                faulty_detail_cls = (
                    page.get_attribute('[data-testid="storage-raid-memberhealth-md0-/dev/sdc1"]', "class") or ""
                )
                check(
                    "detail shows per-member health (mdadm --detail)",
                    "is-ok" in healthy_cls and "is-bad" in faulty_detail_cls,
                    f"{healthy_cls} / {faulty_detail_cls}",
                )
            except Exception as exc:  # noqa: BLE001
                check("detail shows per-member health (mdadm --detail)", False, str(exc)[:160])

            # --- create flow: modal lists only free disks, POST runs via progress
            try:
                page.click('[data-testid="storage-raid-create-btn"]')
                page.wait_for_selector('[data-testid="modal-form-ok"]', timeout=8000)
                md_value = page.input_value('[data-testid="storage-raid-md-input"]')
                check("create dialog pre-fills a free md name", md_value == "md1", md_value)
                disk_ids = page.eval_on_selector_all(
                    '[data-testid^="storage-raid-disk-"]', "(els) => els.map((e) => e.dataset.testid)"
                )
                check(
                    "create dialog excludes existing array members",
                    set(disk_ids) == {"storage-raid-disk-/dev/sdd", "storage-raid-disk-/dev/sde"},
                    str(disk_ids),
                )
                page.check('[data-testid="storage-raid-disk-/dev/sdd"]')
                page.check('[data-testid="storage-raid-disk-/dev/sde"]')
                page.click('[data-testid="modal-form-ok"]')
                page.wait_for_selector('[data-testid="raid-op-item"]', timeout=8000)
                row_cls = page.get_attribute('[data-testid="raid-op-item"]', "class") or ""
                check(
                    "create POST reports through core/progress.js (running row)",
                    "is-done" not in row_cls and "is-failed" not in row_cls,
                    row_cls,
                )
            except Exception as exc:  # noqa: BLE001
                check("create flow renders + progress row", False, str(exc)[:160])

            if not held_create:
                check("create POST was intercepted", False)
            else:
                held_create[-1].fulfill(
                    status=200, content_type="application/json", body=json.dumps({"ok": True, "md": "md1"})
                )
            try:
                page.wait_for_selector('[data-testid="raid-op-item"].is-done', timeout=8000, state="attached")
                check("create task row flips to done on success", True)
            except Exception as exc:  # noqa: BLE001
                check("create task row flips to done on success", False, str(exc)[:160])

            # --- stop flow: confirm dialog + deferred POST -----------------------
            _dismiss_modal(page)  # a failed earlier step must not leave a modal blocking clicks
            try:
                page.click('[data-testid="storage-raid-stop-md0"]')
                page.wait_for_selector('[data-testid="ethos-modal-ok"]', timeout=8000)
                page.click('[data-testid="ethos-modal-ok"]')
                page.wait_for_selector('[data-testid="raid-op-item"]', timeout=8000)
            except Exception as exc:  # noqa: BLE001
                check("stop flow shows confirm + progress row", False, str(exc)[:160])

            if not held_stop:
                check("stop POST was intercepted", False)
            else:
                held_stop[-1].fulfill(
                    status=200, content_type="application/json", body=json.dumps({"ok": True, "md": "md0"})
                )
            try:
                page.wait_for_selector('[data-testid="raid-op-item"].is-done', timeout=8000, state="attached")
                check("stop task row flips to done on success", True)
            except Exception as exc:  # noqa: BLE001
                check("stop task row flips to done on success", False, str(exc)[:160])

            if _js_errors:
                print(f"  [info] page JS errors: {_js_errors[:3]}")
            ctx.close()

            # --- non-admin: the RAID rail section is hidden entirely ------------
            ctx2 = browser.new_context(viewport={"width": 1280, "height": 800})
            page2 = ctx2.new_page()
            try:
                _login(page2, uname, upass)
                if _open_storage(page2):
                    page2.wait_for_selector('[data-testid="storage-shell"]', timeout=8000)
                    page2.wait_for_timeout(1500)  # let the rail render settle
                    raid_tab = page2.query_selector('[data-testid="storage-tab-raid"]')
                    check("RAID rail section hidden for non-admin", raid_tab is None)
                else:
                    check("RAID rail section hidden for non-admin", False, "shell did not boot")
            except Exception as exc:  # noqa: BLE001
                check("RAID rail section hidden for non-admin", False, str(exc)[:160])
            ctx2.close()
            browser.close()
    finally:
        status, _ = _api("DELETE", f"/api/users/{uname}", token=admin_token)
        print(f"  cleanup: deleted temp user '{uname}' ({status})")

    return _report(failures)


def _report(failures) -> int:
    if failures:
        print(f"\nFAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("\nAll RAID panel UI checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
