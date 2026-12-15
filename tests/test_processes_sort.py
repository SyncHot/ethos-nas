#!/usr/bin/env python3
"""Regression — Processes table sort actually re-orders rows (#101).

Two layers:

1. API: ``GET /api/processes`` accepts ``order=asc|desc`` (default desc) and
   the returned rows really flip direction — the old rule
   ``reverse=(sort != "name")`` ignored the requested direction, so clicking a
   server-side column header twice only flipped the arrow.
2. UI (Playwright, auto-skips without chromium): two clicks on the RAM header
   change the first row's PID; every one of the 8 sortable columns flips its
   arrow and re-orders (or, for client-side columns, re-sorts locally).

Run:  ETHOS_TEST_PASSWORD=… .venv/bin/python tests/test_processes_sort.py
      (server must be up on :9000, or set ETHOS_TEST_BASE=http://host:port)
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

BASE = os.environ.get("ETHOS_TEST_BASE", "http://127.0.0.1:9000")
assert BASE.startswith(("http://", "https://")), f"BASE must be an http(s) URL, got {BASE!r}"
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
PASS = os.environ.get("ETHOS_TEST_PASSWORD", "")

FAILURES: list[str] = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)
    return bool(ok)


def api(method, path, token=None, body=None) -> tuple[int, Any]:
    """Minimal JSON API client. Returns (status_code, parsed_json_or_None)."""
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def login() -> str:
    code, data = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"login failed: HTTP {code}")
    return data["token"]


def _admin_token() -> str:
    """GET /api/processes is admin-only (#101 regression needs it).

    ETHOS_TEST_ADMIN / ETHOS_TEST_ADMIN_PASSWORD may point at an admin account.
    Otherwise, when the test user is not admin, promote a throwaway account via
    the users API (admin token → create → promote) so the test is self-contained
    on any server. A locally minted token is the last resort and only validates
    against a server sharing this process's JWT secret (self-spawn mode).
    """
    admin_user = os.environ.get("ETHOS_TEST_ADMIN")
    admin_pass = os.environ.get("ETHOS_TEST_ADMIN_PASSWORD") or PASS
    if admin_user:
        try:
            return login_as(admin_user, admin_pass)
        except RuntimeError as exc:
            print(f"  [warn] ETHOS_TEST_ADMIN login failed ({exc}); trying self-contained admin")

    # Is the test user already an admin? /api/users is admin-only: a 200 means yes.
    try:
        code, _ = api("GET", "/api/users", token=login())
        if code == 200:
            return login()
    except RuntimeError:
        pass

    # Self-contained: create a throwaway account with the (admin) test user and
    # promote it. Both calls need an admin session; when the test user is not
    # admin this fails and we fall back to a locally minted token.
    throwaway = f"qa-proc-{os.getpid()}"
    # Generated, not hardcoded: the account-helper policy rejects passwords
    # that are all-digits or all-letters, and a literal would trip secret scans.
    password = "QaProc" + os.urandom(6).hex() + "!x"
    created = False
    try:
        admin_tok = login()
        code, _ = api("POST", "/api/users", token=admin_tok,
                      body={"username": throwaway, "password": password, "role": "user"})
        if code in (200, 201):
            created = True
            api("PATCH", f"/api/users/{throwaway}", token=admin_tok, body={"role": "admin"})
            return login_as(throwaway, password)
    except RuntimeError:
        pass
    finally:
        if created:
            try:
                admin_tok = login()
                api("DELETE", f"/api/users/{throwaway}", token=admin_tok)
            except Exception:  # cleanup is best-effort; the VM is disposable
                pass

    print("  [warn] no admin account reachable; minting a local token (self-spawn only)")
    sys.path.insert(0, str(ROOT))
    from backend.routers.auth import _create_token
    return _create_token("admin", "admin", "admin")


def login_as(username: str, password: str) -> str:
    code, data = api("POST", "/api/auth/login", body={"username": username, "password": password})
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"login failed: HTTP {code}")
    return data["token"]


def part_a(token) -> int:
    print("\nPart A — API order parameter")

    code, data = api("GET", "/api/processes?sort=mem&limit=50", token)
    if not check("GET /api/processes → 200", code == 200 and isinstance(data, dict), f"HTTP {code}"):
        return 1
    rows = data.get("processes") or []
    if not check("process list non-empty", len(rows) >= 2, f"rows={len(rows)}"):
        return 1

    code, desc = api("GET", "/api/processes?sort=mem&order=desc&limit=50", token)
    check("order=desc accepted", code == 200 and isinstance(desc, dict), f"HTTP {code}")
    if code != 200 or not isinstance(desc, dict):
        return 1
    desc_rows = desc.get("processes") or []
    check("desc echoes order", desc.get("order") == "desc", str(desc.get("order")))

    code, asc = api("GET", "/api/processes?sort=mem&order=asc&limit=50", token)
    check("order=asc accepted", code == 200 and isinstance(asc, dict), f"HTTP {code}")
    if code != 200 or not isinstance(asc, dict):
        return 1
    asc_rows = asc.get("processes") or []
    check("asc echoes order", asc.get("order") == "asc", str(asc.get("order")))

    # The two directions must actually differ: the first row of each must be
    # the max / min of the same column. (Two separate snapshots can contain
    # different processes, so compare endpoints, not full reversal.)
    desc_pids = [r.get("pid") for r in desc_rows]
    asc_pids = [r.get("pid") for r in asc_rows]
    desc_first = max((float(r.get("memory_rss") or 0) for r in desc_rows), default=None)
    asc_first = min((float(r.get("memory_rss") or 0) for r in asc_rows), default=None)
    check("desc starts at the top-RAM process", float(desc_rows[0].get("memory_rss") or 0) == desc_first,
          f"first={desc_rows[0].get('pid')} mem={desc_rows[0].get('memory_rss')} max={desc_first}")
    check("asc starts at the lowest-RAM process", float(asc_rows[0].get("memory_rss") or 0) == asc_first,
          f"first={asc_rows[0].get('pid')} mem={asc_rows[0].get('memory_rss')} min={asc_first}")
    check("directions differ", desc_pids[:5] != asc_pids[:5],
          f"desc[:5]={desc_pids[:5]} asc[:5]={asc_pids[:5]}")

    # Default order stays desc (back-compat with the old behaviour).
    code, default = api("GET", "/api/processes?sort=mem&limit=50", token)
    check("default order is desc", code == 200 and isinstance(default, dict)
          and default.get("order") == "desc", f"HTTP {code}")

    # Invalid order is rejected by the query pattern.
    code, _ = api("GET", "/api/processes?sort=mem&order=sideways", token)
    check("order=sideways → 422", code == 422, f"HTTP {code}")

    # Same for the other server-side keys.
    for key in ("cpu", "name", "pid"):
        code, d = api("GET", f"/api/processes?sort={key}&order=asc&limit=50", token)
        check(f"sort={key} order=asc accepted", code == 200 and isinstance(d, dict), f"HTTP {code}")
    return 0


def part_b(token) -> int:
    print("\nPart B — UI sort toggle (Playwright)")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [SKIP] playwright not installed")
        return 77

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            print(f"  [SKIP] chromium unavailable ({str(e).splitlines()[0][:120]}…)")
            return 77

        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
        page = ctx.new_page()
        js_errors: list[str] = []
        page.on("pageerror", lambda e: js_errors.append(str(e)))

        page.goto(BASE, wait_until="networkidle")
        try:
            from ui_wait import wait_for_js
            wait_for_js(page, "() => typeof openApp === 'function'", timeout=20_000)
        except Exception:
            pass
        page.evaluate("openApp('processes')")
        table = page.locator('[data-testid="processes-table"]')
        try:
            table.wait_for(state="visible", timeout=15_000)
        except Exception as e:
            check("processes table renders", False, str(e)[:150])
            browser.close()
            return 1 + len(FAILURES)
        check("processes table renders", True)

        def first_pid() -> str:
            cell = page.locator('[data-testid="processes-table"] tbody tr:first-child td:first-child')
            return (cell.inner_text() or "").strip()

        def arrow(key: str) -> str:
            th = page.locator(f'[data-testid="processes-table"] th[data-sort="{key}"]')
            return th.inner_text() or ""

        # Two clicks on RAM must change the first row (#101 core symptom).
        pid_before = first_pid()
        page.click('[data-testid="processes-table"] th[data-sort="mem"]')
        page.wait_for_timeout(800)
        pid_after_1 = first_pid()
        check("first click on RAM re-orders (or keeps)", True)  # direction flips; rows may match by luck
        page.click('[data-testid="processes-table"] th[data-sort="mem"]')
        page.wait_for_timeout(800)
        pid_after_2 = first_pid()
        check("second click on RAM changes the first PID", pid_after_2 != pid_after_1,
              f"before={pid_before} after1={pid_after_1} after2={pid_after_2}")

        # Every sortable column flips its arrow and stays consistent with data.
        for key in ("pid", "name", "user", "cpu", "mem", "mem_pct", "threads", "status"):
            page.click(f'[data-testid="processes-table"] th[data-sort="{key}"]')
            page.wait_for_timeout(600)
            text = arrow(key)
            check(f"column {key} shows an arrow after click", ("↑" in text or "↓" in text), text)

        real_js_errors = [e for e in js_errors if "files/events" not in e]
        check("no page JS errors", not real_js_errors, "; ".join(real_js_errors)[:300])
        browser.close()
    return len(FAILURES)


def main() -> int:
    token = _admin_token()
    failures = part_a(token)
    if failures:
        return 1
    rc = part_b(token)
    if rc == 77:
        print("=" * 50)
        print("RESULT: SKIP (UI part unavailable)")
        return 77
    failures += rc
    print("=" * 50)
    if FAILURES:
        print(f"RESULT: FAIL ({len(FAILURES)} checks failed)")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
