#!/usr/bin/env python3
"""Global WebSocket liveness (#105) — heartbeats + reconnect after a network drop.

The four global sockets (/ws/notifications, /ws/stats, /ws/files/events,
/ws/logs) used to run without a heartbeat and without any liveness guard:
after a black-hole network drop (Wi-Fi loss, cable pull) the browser never
fires close/error, so the streams stayed half-open until a full page reload.

This test drives the real shell in Chromium and checks:

  • all four global sockets declare a heartbeat interval (static source check);
  • {"type":"ping"} frames are observed on the wire for /ws/notifications;
  • after context.set_offline → restore, /ws/notifications reconnects within
    the backoff window (a second socket instance opens) and delivers again
    (a notification posted over REST lands in the bell badge);
  • no reconnect storm while healthy — the open count stays flat across the
    stability window.

Modes:
  • ETHOS_TEST_BASE set (run_tests.py / QA VM): targets that instance and
    authenticates through POST /api/auth/login (ETHOS_TEST_USER/PASSWORD).
  • otherwise: boots an isolated instance (free port, temp data dir, test-only
    JWT secret) and injects a minted token.

    .venv/bin/python tests/test_ws_heartbeat.py
"""

from __future__ import annotations

import base64
import hashlib
import hmac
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
SECRET = "ws-heartbeat-test-secret"
BASE = os.environ.get("ETHOS_TEST_BASE", "").strip()
STABILITY_SEC = int(os.environ.get("ETHOS_WS_STABILITY_SEC", "40"))
OFFLINE_SEC = 8  # black-hole window — long enough that no FIN can arrive
RECONNECT_TIMEOUT_SEC = 25  # first backoff step is ~0.5–1 s; generous ceiling

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _mint_token() -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": "ws-heartbeat-test",
                "role": "admin",
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _api(base: str, method: str, path: str, token: str | None = None, body=None):
    req = urllib.request.Request(base + path, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _login(base: str) -> str:
    user = os.environ.get("ETHOS_TEST_USER", "admin")
    password = os.environ.get("ETHOS_TEST_PASSWORD", "")
    code, data = _api(base, "POST", "/api/auth/login", body={"username": user, "password": password})
    if code != 200 or not data.get("token"):
        return ""
    return str(data["token"])


def _wait_up(base: str, proc: subprocess.Popen, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=3)
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 401:  # up — auth wall, exactly like the health check
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


# Injected before any page script: counts WebSocket opens per URL and heartbeat
# pings sent, so the test can assert reconnects without touching app internals.
TRACKER_JS = """
(() => {
    const Native = window.WebSocket;
    window.__wsOpens = [];
    window.__wsEvents = [];
    window.__wsPings = 0;
    const rec = (e) => { e.t = Date.now(); window.__wsEvents.push(e); };
    window.addEventListener('online', () => rec({ kind: 'net-online' }));
    window.addEventListener('offline', () => rec({ kind: 'net-offline' }));
    class TrackedWebSocket extends Native {
        constructor(url, protocols) {
            super(url, protocols);
            const u = String(url);
            window.__wsOpens.push({ url: u, t: Date.now() });
            this.addEventListener('open', () => rec({ kind: 'open', url: u }));
            this.addEventListener('close', (ev) => rec({ kind: 'close', url: u, code: ev.code }));
            this.addEventListener('error', () => rec({ kind: 'error', url: u }));
        }
        send(data) {
            try {
                const frame = JSON.parse(data);
                if (frame && frame.type === 'ping') window.__wsPings += 1;
            } catch (err) { /* not JSON — a normal payload */ }
            return super.send(data);
        }
    }
    window.WebSocket = TrackedWebSocket;
})();
"""


def _badge(page) -> int:
    return page.evaluate(
        "() => { const b = document.getElementById('notificationCount');"
        " if (!b || b.style.display === 'none') return 0;"
        " const n = parseInt(b.textContent, 10); return Number.isFinite(n) ? n : 0; }"
    )


def _post_notification(base: str, token: str, title: str) -> tuple[int, str | None]:
    code, data = _api(
        base,
        "POST",
        "/api/notifications",
        token=token,
        body={"kind": "info", "title": title, "message": "ws-heartbeat test"},
    )
    event = data.get("event") or {}
    nid = str(event["id"]) if event.get("id") else None
    return code, nid


def main() -> int:
    proc = None
    log = None
    data_dir = None
    base = BASE
    token = ""
    created_ids: list[str] = []

    if base:
        if not os.environ.get("ETHOS_TEST_PASSWORD"):
            print("[SKIP] ETHOS_TEST_PASSWORD is not set — cannot log in to the live instance")
            return 77
        token = _login(base)
        if not token:
            print(f"[SKIP] login against {base} failed")
            return 77
    else:
        data_dir = Path(tempfile.mkdtemp(prefix="ethos-ws-heartbeat-"))
        port = _free_port()
        base = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "ETHOS_PORT": str(port),
            "ETHOS_DATA_DIR": str(data_dir),
            "ETHOS_JWT_SECRET": SECRET,
            "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        }
        log = open(data_dir / "server.log", "w")
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        if not _wait_up(base, proc):
            print("Instance failed to start. Log tail:")
            print((data_dir / "server.log").read_text()[-3000:])
            return 1
        token = _mint_token()

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script("localStorage.setItem('token', %r);" % token)
            page.add_init_script(TRACKER_JS)
            page.goto(base + "/", wait_until="domcontentloaded")
            for _ in range(200):  # CSP has no 'unsafe-eval': poll, don't wait_for_function(str)
                if page.evaluate("() => typeof window.openApp === 'function'"):
                    break
                page.wait_for_timeout(50)

            def opens(needle: str = "/ws/notifications") -> int:
                return page.evaluate("(n) => (window.__wsOpens || []).filter((o) => o.url.includes(n)).length", needle)

            # 1 — static: every global socket declares a heartbeat interval.
            for rel in (
                "frontend/static/core/notification-center.js",
                "frontend/static/apps/overview.js",
                # #246: the FM file-events socket moved to files/events.js.
                "frontend/static/apps/files/events.js",
                "frontend/static/core/log-stream.js",
            ):
                src = (ROOT / rel).read_text(encoding="utf-8")
                check(f"{rel} passes a heartbeat interval", "heartbeatMs" in src)

            # 2 — first connection opens and delivers.
            deadline = time.time() + 20
            while time.time() < deadline and opens() < 1:
                page.wait_for_timeout(250)
            check("notifications socket opened", opens() >= 1, f"opens={opens()}")

            # The browser must have received the updated modules — a stale
            # serve would silently invalidate every dynamic check below.
            for rel, needle in (("core/ws.js", "onNetworkOnline"), ("core/notification-center.js", "heartbeatMs")):
                fresh = page.evaluate(
                    """async ([p, needle]) => {
                        try {
                            const r = await fetch('/static/' + p);
                            return (await r.text()).includes(needle);
                        } catch (err) { return 'fetch-failed: ' + String(err); }
                    }""",
                    [rel, needle],
                )
                check(f"page serves the updated {rel}", fresh is True, str(fresh))

            # Delivery echoes need the right to publish: POST /api/notifications
            # is admin-only (no package_id). A non-admin base account on a live
            # instance gets 403 — the role-independent checks below still run.
            badge0 = _badge(page)
            post1, nid1 = _post_notification(base, token, f"ws-heartbeat pre-{int(time.time())}")
            if nid1:
                created_ids.append(nid1)
            if post1 == 200:
                delivered = False
                deadline = time.time() + 10
                while time.time() < deadline and not delivered:
                    delivered = _badge(page) > badge0
                    if not delivered:
                        page.wait_for_timeout(250)
                check(
                    "live socket delivers a posted notification",
                    delivered,
                    f"POST={post1} badge {badge0} -> {_badge(page)}",
                )
            else:
                print(
                    f"  [note] POST /api/notifications returned {post1} — "
                    "base account cannot publish; delivery echo skipped"
                )

            # 3 — black-hole drop, then restore: the socket must reconnect.
            context.set_offline(True)
            page.wait_for_timeout(OFFLINE_SEC * 1000)
            check("no retry fires while the network is down", opens() == 1, f"opens={opens()}")
            context.set_offline(False)
            deadline = time.time() + RECONNECT_TIMEOUT_SEC
            while time.time() < deadline and opens() < 2:
                page.wait_for_timeout(250)
            check("notifications socket reopens after network restore", opens() >= 2, f"opens={opens()}")

            # 4 — the reopened socket delivers too.
            # Read the baseline BEFORE the POST (same order as step 2): the
            # broadcast is async and can land before the HTTP response returns,
            # so a post-POST baseline already includes the new event and the
            # "> baseline" wait can never be satisfied (#113 false FAIL).
            badge1 = _badge(page)
            post2, nid2 = _post_notification(base, token, f"ws-heartbeat post-{int(time.time())}")
            if nid2:
                created_ids.append(nid2)
            if post2 == 200:
                delivered2 = False
                deadline = time.time() + 10
                while time.time() < deadline and not delivered2:
                    delivered2 = _badge(page) > badge1
                    if not delivered2:
                        page.wait_for_timeout(250)
                check("reopened socket delivers a posted notification", delivered2, f"badge {badge1} -> {_badge(page)}")
            else:
                print(
                    f"  [note] POST /api/notifications returned {post2} — "
                    "base account cannot publish; delivery echo skipped"
                )

            # 5 — healthy connection: heartbeat pings observed, no reconnect storm.
            opens_before = opens()
            pings_before = page.evaluate("() => window.__wsPings || 0")
            page.wait_for_timeout(STABILITY_SEC * 1000)
            pings_after = page.evaluate("() => window.__wsPings || 0")
            check(
                "heartbeat pings observed on the healthy socket",
                pings_after >= pings_before + 1,
                f"pings {pings_before} -> {pings_after}",
            )
            check("no reconnect storm while healthy", opens() == opens_before, f"opens {opens_before} -> {opens()}")
            check("no page errors", not errors, "; ".join(errors[:3]))

            diag = page.evaluate(
                "() => ({ opens: (window.__wsOpens || []).map((o) => o.url.split('?')[0]),"
                " events: window.__wsEvents || [], pings: window.__wsPings || 0 })"
            )
            print("  [diag] opens:", diag["opens"])
            print("  [diag] events:", json.dumps(diag["events"])[:1200])
            print("  [diag] pings:", diag["pings"])

            context.close()
            browser.close()
    finally:
        for nid in created_ids:
            _api(base, "DELETE", f"/api/notifications/{nid}", token=token)
        if proc:
            proc.terminate()
            try:
                proc.communicate(timeout=15)
            except Exception:
                proc.kill()
                proc.communicate()
        if log:
            log.close()
        if data_dir:
            shutil.rmtree(data_dir, ignore_errors=True)

    failed = [row for row in RESULTS if not row[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
