#!/usr/bin/env python3
"""Offline tests for LAN/Wi-Fi selection (service + router, mocked helper)."""

import json
import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.config import settings  # noqa: E402
from backend.services import network_manager_service as netmgr  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _status_ok(wired=True, wifi=False, wifi_ssid=None, route_dev=None):
    return {
        "ok": True,
        "available": True,
        "backend": "networkmanager",
        "reason": None,
        "wired": {
            "present": True,
            "connected": wired,
            "interface": "enp3s0",
            "ipv4": "192.168.1.50" if wired else None,
            "connection": "Wired connection 1" if wired else None,
        },
        "wifi": {
            "present": True,
            "connected": wifi,
            "interface": "wlp2s0",
            "ssid": wifi_ssid,
            "signal": 70 if wifi else None,
            "ipv4": "192.168.1.70" if wifi else None,
            "connection": "ethos-wifi" if wifi else None,
        },
        "saved_ssids": ["Home WiFi"],
    }


def _raises(fn, exc):
    try:
        fn()
    except exc as error:
        return error
    return None


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ethos-network-manager-"))
    old_data_dir = settings.DATA_DIR
    old_scan_cache = settings.NETWORK_SCAN_CACHE_SECONDS
    old_connectivity_cache = settings.NETWORK_CONNECTIVITY_CACHE_SECONDS
    old_helper = settings.NETWORK_HELPER
    old_via_sudo = settings.NETWORK_VIA_SUDO
    old_timeout = settings.NETWORK_HELPER_TIMEOUT
    old_call = netmgr._call_helper
    old_route = netmgr._default_route_dev
    old_notify = netmgr._notify
    settings.DATA_DIR = tmp
    settings.NETWORK_CONNECTIVITY_CACHE_SECONDS = 0
    netmgr.reset_state()
    notifications = []
    netmgr._notify = lambda kind, title, message="": notifications.append((kind, title, message))
    route_dev = {"value": "enp3s0"}
    netmgr._default_route_dev = lambda: route_dev["value"]

    calls = []
    helper_state = {"status": _status_ok(wired=True, wifi=False), "raise": None, "scan": None}

    def fake_call(request, timeout=None):
        calls.append(dict(request))
        if helper_state["raise"] is not None:
            raise helper_state["raise"]
        action = request.get("action")
        if action == "status":
            return helper_state["status"]
        if action == "scan_wifi":
            return helper_state["scan"] or {"ok": True, "networks": [], "wifi_present": True}
        if action == "connect_wifi":
            return {"ok": True, "connected_ssid": request.get("ssid")}
        if action == "prefer_uplink":
            return {"ok": True}
        return {"ok": True}

    netmgr._call_helper = fake_call

    try:
        # ── connectivity ────────────────────────────────────────────────────
        conn = netmgr.get_connectivity()
        check(
            "connectivity: available + default preferred LAN + active wired",
            conn["available"] is True
            and conn["backend"] == "networkmanager"
            and conn["preferred"] == "lan"
            and conn["last_ssid"] is None
            and conn["active_uplink"] == "lan"
            and conn["wired"]["connected"] is True
            and conn["wired"]["interface"] == "enp3s0"
            and conn["wifi"]["present"] is True
            and conn["wifi"]["connected"] is False,
            json.dumps(conn),
        )
        check(
            "preferences: default is LAN with no saved SSID",
            netmgr.get_preferences() == {"preferred": "lan", "last_ssid": None},
        )

        # ── connectivity cache ─────────────────────────────────────────────
        settings.NETWORK_CONNECTIVITY_CACHE_SECONDS = 5
        calls.clear()
        conn_cached = netmgr.get_connectivity()
        calls_after_first = len(calls)
        helper_state["status"] = _status_ok(wired=False, wifi=False)
        conn_again = netmgr.get_connectivity()
        calls_after_second = len(calls)
        check(
            "connectivity cache: second call within cache window uses cached data",
            calls_after_second == calls_after_first and conn_again == conn_cached,
            json.dumps({"calls_first": calls_after_first, "calls_second": calls_after_second}),
        )
        # Reset cache for remaining tests
        settings.NETWORK_CONNECTIVITY_CACHE_SECONDS = 0
        netmgr.reset_state()

        helper_state["status"] = _status_ok(wired=True, wifi=True, wifi_ssid="Home WiFi")
        route_dev["value"] = "wlp2s0"
        conn = netmgr.get_connectivity()
        check(
            "connectivity: Wi-Fi default route reports active wifi", conn["active_uplink"] == "wifi", json.dumps(conn)
        )
        route_dev["value"] = "enp3s0"
        conn = netmgr.get_connectivity()
        check("connectivity: wired default route reports active lan", conn["active_uplink"] == "lan")

        helper_state["status"] = {
            "ok": True,
            "available": False,
            "backend": "unavailable",
            "reason": "NetworkManager is not available on this host",
        }
        conn = netmgr.get_connectivity()
        check(
            "connectivity: unavailable NetworkManager returns available:false + reason",
            conn["available"] is False
            and conn["backend"] == "unavailable"
            and "NetworkManager" in conn["reason"]
            and conn["wired"]["present"] is False,
            json.dumps(conn),
        )
        helper_state["status"] = _status_ok()
        helper_state["raise"] = netmgr.NetworkUnavailable("helper missing")
        conn = netmgr.get_connectivity()
        check(
            "connectivity: missing helper degrades to available:false (200 path)",
            conn["available"] is False and "helper missing" in conn["reason"],
            json.dumps(conn),
        )
        helper_state["raise"] = None

        # ── scan + cache ────────────────────────────────────────────────────
        settings.NETWORK_SCAN_CACHE_SECONDS = 10
        helper_state["scan"] = {
            "ok": True,
            "wifi_present": True,
            "networks": [
                {
                    "ssid": "Slow",
                    "signal": 20,
                    "security": "wpa-psk",
                    "security_label": "WPA2",
                    "connected": False,
                    "saved": False,
                },
                {
                    "ssid": "Fast",
                    "signal": 90,
                    "security": "sae",
                    "security_label": "WPA3",
                    "connected": False,
                    "saved": True,
                },
                {
                    "ssid": "Open",
                    "signal": 50,
                    "security": "open",
                    "security_label": "Open",
                    "connected": True,
                    "saved": False,
                },
            ],
        }
        calls.clear()
        scan = netmgr.scan_wifi(refresh=True)
        check(
            "scan: normalizes, sorts connected first then signal, no secrets",
            scan["available"] is True
            and scan["cached"] is False
            and [item["ssid"] for item in scan["networks"]] == ["Open", "Fast", "Slow"]
            and set(scan["networks"][0]) == {"ssid", "signal", "security", "security_label", "connected", "saved"},
            json.dumps(scan),
        )
        calls.clear()
        cached = netmgr.scan_wifi(refresh=False)
        check("scan: second call within 10 s uses the cache", cached["cached"] is True and not calls)
        check("scan: cached payload preserves scanned_at", cached["scanned_at"] == scan["scanned_at"])
        netmgr.scan_wifi(refresh=True)
        check("scan: refresh=1 bypasses the cache", len(calls) == 1)

        helper_state["scan"] = {
            "ok": True,
            "wifi_present": True,
            "networks": [
                {
                    "ssid": f"Net {index:02d}",
                    "signal": 100 - index,
                    "security": "wpa-psk",
                    "security_label": "WPA2",
                    "connected": False,
                    "saved": False,
                }
                for index in range(50)
            ],
        }
        capped = netmgr.scan_wifi(refresh=True)
        check("scan: caps at 40 networks", len(capped["networks"]) == 40 and len(capped["networks"]) < 50)
        helper_state["scan"] = None
        helper_state["raise"] = netmgr.NetworkUnavailable("NetworkManager missing")
        unavailable_scan = netmgr.scan_wifi(refresh=True)
        check(
            "scan: unavailable NetworkManager returns empty available:false",
            unavailable_scan["available"] is False
            and unavailable_scan["networks"] == []
            and "NetworkManager" in unavailable_scan["reason"],
            json.dumps(unavailable_scan),
        )
        helper_state["raise"] = None

        # ── mutation validation + success/prefs/notifications ───────────────
        calls.clear()
        check(
            "connect rejects empty SSID",
            _raises(lambda: netmgr.connect_wifi("", "password1", "wpa-psk"), netmgr.NetworkValidationError) is not None,
        )
        check(
            "connect rejects unsupported security",
            _raises(lambda: netmgr.connect_wifi("X", "", "wep"), netmgr.NetworkValidationError) is not None,
        )
        check(
            "connect rejects open network with password",
            _raises(lambda: netmgr.connect_wifi("X", "password1", "open"), netmgr.NetworkValidationError) is not None,
        )
        check(
            "connect rejects short WPA password",
            _raises(lambda: netmgr.connect_wifi("X", "short", "wpa-psk"), netmgr.NetworkValidationError) is not None,
        )
        check("invalid connect requests never call the helper", not calls)

        logs = []

        class Capture(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        logger = logging.getLogger("ethos-nas.services.network_manager_service")
        handler = Capture()
        logger.addHandler(handler)
        try:
            calls.clear()
            secret = "very-secret-wifi-42"
            helper_state["status"] = _status_ok(wired=True, wifi=True, wifi_ssid="Home WiFi")
            route_dev["value"] = "wlp2s0"
            notifications.clear()
            conn = netmgr.connect_wifi("Home WiFi", secret, "wpa-psk")
        finally:
            logger.removeHandler(handler)
        check(
            "connect sends exact helper payload with selected security",
            calls
            and calls[0]
            == {
                "action": "connect_wifi",
                "ssid": "Home WiFi",
                "security": "wpa-psk",
                "password": secret,
            },
            str(calls),
        )
        check(
            "connect saves preferred=wifi + last_ssid",
            netmgr.get_preferences() == {"preferred": "wifi", "last_ssid": "Home WiFi"},
        )
        check(
            "connect returns fresh connectivity with active wifi",
            conn["preferred"] == "wifi" and conn["last_ssid"] == "Home WiFi" and conn["active_uplink"] == "wifi",
            json.dumps(conn),
        )
        check("connect emits a Notification Center event", any(item[1] == "Wi-Fi connected" for item in notifications))
        check(
            "connect never logs or returns the password",
            secret not in json.dumps(conn) and all(secret not in line for line in logs),
            str(logs),
        )

        # Saved profile connect with empty password is accepted by service.
        calls.clear()
        netmgr.connect_wifi("Home WiFi", "", "wpa-psk")
        check(
            "saved network allows empty password in service call",
            calls[0]["password"] == "" and calls[0]["ssid"] == "Home WiFi",
        )

        # ── preferred uplink ────────────────────────────────────────────────
        check(
            "uplink rejects invalid mode",
            _raises(lambda: netmgr.set_preferred_uplink("lte"), netmgr.NetworkValidationError) is not None,
        )
        check(
            "uplink rejects ssid in LAN mode",
            _raises(lambda: netmgr.set_preferred_uplink("lan", "Home"), netmgr.NetworkValidationError) is not None,
        )
        old_store = netmgr._prefs_store()
        old_store.save({"preferred": "lan", "last_ssid": None})
        calls.clear()
        conflict = _raises(lambda: netmgr.set_preferred_uplink("wifi"), netmgr.NetworkConflict)
        check("uplink wifi without a saved SSID is a 409 conflict", conflict is not None and not calls)

        old_store.save({"preferred": "wifi", "last_ssid": "Home WiFi"})
        helper_state["status"] = _status_ok(wired=True, wifi=False)
        route_dev["value"] = "enp3s0"
        calls.clear()
        notifications.clear()
        conn = netmgr.set_preferred_uplink("lan")
        check(
            "uplink lan calls helper and keeps last_ssid",
            calls[0] == {"action": "prefer_uplink", "mode": "lan", "ssid": None}
            and netmgr.get_preferences() == {"preferred": "lan", "last_ssid": "Home WiFi"},
            json.dumps(calls),
        )
        check(
            "uplink lan returns connectivity preferring LAN",
            conn["preferred"] == "lan" and conn["last_ssid"] == "Home WiFi",
        )
        check("uplink lan emits notification", any(item[1] == "Using LAN" for item in notifications))

        helper_state["status"] = _status_ok(wired=True, wifi=True, wifi_ssid="Home WiFi")
        route_dev["value"] = "wlp2s0"
        calls.clear()
        conn = netmgr.set_preferred_uplink("wifi")
        check(
            "uplink wifi without ssid reuses last_ssid",
            calls[0] == {"action": "prefer_uplink", "mode": "wifi", "ssid": "Home WiFi"}
            and netmgr.get_preferences() == {"preferred": "wifi", "last_ssid": "Home WiFi"},
            json.dumps(calls),
        )
        check("uplink wifi returns connectivity", conn["preferred"] == "wifi" and conn["active_uplink"] == "wifi")

        # Helper error mapping (through service wrappers).
        helper_state["raise"] = netmgr.NetworkConflict("LAN is not connected")
        check(
            "helper conflict maps to NetworkConflict",
            _raises(lambda: netmgr.set_preferred_uplink("lan"), netmgr.NetworkConflict) is not None,
        )
        helper_state["raise"] = None

        # Busy mutation lock.
        netmgr._MUTATION_LOCK.acquire()
        try:
            busy = _raises(lambda: netmgr.connect_wifi("Home WiFi", "", "wpa-psk"), netmgr.NetworkConflict)
        finally:
            netmgr._MUTATION_LOCK.release()
        check("concurrent mutation returns NetworkConflict", busy is not None and "in progress" in str(busy))

        # ── _call_helper subprocess mapping (real fixture script) ───────────
        helper_script = tmp / "fake-helper"
        helper_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "if len(sys.argv) != 1:\n"
            "    sys.exit(99)\n"
            "req = json.load(sys.stdin)\n"
            "action = req.get('action')\n"
            "if action == 'ok':\n"
            "    print(json.dumps({'ok': True, 'seen': req}))\n"
            "elif action == 'auth':\n"
            "    print(json.dumps({'ok': False, 'error_code': 'auth_failed', 'detail': 'bad password'}))\n"
            "    sys.exit(1)\n"
            "elif action == 'unavailable':\n"
            "    print(json.dumps({'ok': False, 'error_code': 'unavailable', 'detail': 'no NM'}))\n"
            "    sys.exit(1)\n"
            "elif action == 'timeout':\n"
            "    time.sleep(2)\n"
            "elif action == 'garbage':\n"
            "    print('not json')\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        helper_script.chmod(0o755)
        settings.NETWORK_HELPER = str(helper_script)
        settings.NETWORK_VIA_SUDO = False
        settings.NETWORK_HELPER_TIMEOUT = 5
        netmgr._call_helper = old_call
        try:
            response = netmgr._call_helper({"action": "ok", "password": "fixture-secret"})
            check(
                "_call_helper returns helper JSON for ok response",
                response.get("ok") is True and response["seen"]["password"] == "fixture-secret",
            )
            auth_error = _raises(lambda: netmgr._call_helper({"action": "auth"}), netmgr.NetworkValidationError)
            check(
                "_call_helper maps auth_failed to NetworkValidationError",
                auth_error is not None and "bad password" in str(auth_error),
            )
            unavailable_error = _raises(
                lambda: netmgr._call_helper({"action": "unavailable"}), netmgr.NetworkUnavailable
            )
            check("_call_helper maps unavailable to NetworkUnavailable", unavailable_error is not None)
            garbage_error = _raises(lambda: netmgr._call_helper({"action": "garbage"}), netmgr.NetworkBadGateway)
            check("_call_helper rejects non-JSON stdout", garbage_error is not None)
            timeout_error = _raises(
                lambda: netmgr._call_helper({"action": "timeout"}, timeout=0), netmgr.NetworkTimeout
            )
            check("_call_helper maps subprocess timeout to NetworkTimeout", timeout_error is not None)
        finally:
            netmgr._call_helper = fake_call
            settings.NETWORK_HELPER = old_helper
            settings.NETWORK_VIA_SUDO = old_via_sudo
            settings.NETWORK_HELPER_TIMEOUT = old_timeout

        # ── router roles + error codes via a minimal FastAPI app ────────────
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.middleware.base import BaseHTTPMiddleware

        from backend.routers import network as network_router
        from backend.routers.auth import require_admin  # noqa: F401 — referenced by route dependency

        class IdentityMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                role = request.headers.get("x-test-role", "user")
                request.state.current_user = {"username": "tester", "role": role}
                return await call_next(request)

        app = FastAPI()
        app.add_middleware(IdentityMiddleware)
        app.include_router(network_router.router, prefix="/api/network")
        client = TestClient(app)

        fake_get = lambda: {"available": True, "preferred": "lan", "active_uplink": "lan"}
        fake_scan = lambda refresh=False: {"available": True, "networks": [], "cached": False}
        fake_connect = lambda ssid, password, security: {"available": True, "preferred": "wifi", "last_ssid": ssid}
        fake_uplink = lambda mode, ssid=None: {"available": True, "preferred": mode, "last_ssid": ssid}
        old_router_fns = (
            netmgr.get_connectivity,
            netmgr.scan_wifi,
            netmgr.connect_wifi,
            netmgr.set_preferred_uplink,
        )
        netmgr.get_connectivity = fake_get
        netmgr.scan_wifi = fake_scan
        netmgr.connect_wifi = fake_connect
        netmgr.set_preferred_uplink = fake_uplink
        try:
            user_h = {"X-Test-Role": "user"}
            admin_h = {"X-Test-Role": "admin"}
            check(
                "API connectivity is available to a logged-in user",
                client.get("/api/network/connectivity", headers=user_h).status_code == 200,
            )
            check(
                "API scan rejects non-admin (403)",
                client.get("/api/network/wifi/networks", headers=user_h).status_code == 403,
            )
            check(
                "API scan is available to admin",
                client.get("/api/network/wifi/networks", headers=admin_h).status_code == 200,
            )
            check(
                "API connect rejects non-admin (403)",
                client.post(
                    "/api/network/wifi/connect",
                    headers=user_h,
                    json={"ssid": "Home", "password": "password1", "security": "wpa-psk"},
                ).status_code
                == 403,
            )
            check(
                "API uplink rejects non-admin (403)",
                client.post("/api/network/uplink", headers=user_h, json={"mode": "lan"}).status_code == 403,
            )
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk"},
            )
            check(
                "API connect returns refreshed connectivity",
                r.status_code == 200 and r.json()["last_ssid"] == "Home WiFi",
                r.text,
            )
            r = client.post("/api/network/uplink", headers=admin_h, json={"mode": "lan"})
            check(
                "API uplink returns refreshed connectivity",
                r.status_code == 200 and r.json()["preferred"] == "lan",
                r.text,
            )
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk", "extra": 1},
            )
            check("API rejects unknown body keys (422)", r.status_code == 422, r.text)

            def set_raise(error):
                def _fn(*args, **kwargs):
                    raise error

                return _fn

            netmgr.connect_wifi = set_raise(netmgr.NetworkValidationError("bad password"))
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "bad", "security": "wpa-psk"},
            )
            check("API maps validation/auth failure to 400", r.status_code == 400 and "bad password" in r.text, r.text)
            netmgr.connect_wifi = set_raise(netmgr.NetworkConflict("LAN is not connected"))
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk"},
            )
            check("API maps state conflict to 409", r.status_code == 409, r.text)
            netmgr.connect_wifi = set_raise(netmgr.NetworkUnavailable("no helper"))
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk"},
            )
            check("API maps unavailable helper to 503", r.status_code == 503, r.text)
            netmgr.connect_wifi = set_raise(netmgr.NetworkTimeout("timed out"))
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk"},
            )
            check("API maps timeout to 504", r.status_code == 504, r.text)
            netmgr.connect_wifi = set_raise(netmgr.NetworkBadGateway("nm failed"))
            r = client.post(
                "/api/network/wifi/connect",
                headers=admin_h,
                json={"ssid": "Home WiFi", "password": "password1", "security": "wpa-psk"},
            )
            check("API maps NetworkManager failure to 502", r.status_code == 502, r.text)
        finally:
            (
                netmgr.get_connectivity,
                netmgr.scan_wifi,
                netmgr.connect_wifi,
                netmgr.set_preferred_uplink,
            ) = old_router_fns
    finally:
        settings.DATA_DIR = old_data_dir
        settings.NETWORK_SCAN_CACHE_SECONDS = old_scan_cache
        settings.NETWORK_CONNECTIVITY_CACHE_SECONDS = old_connectivity_cache
        settings.NETWORK_HELPER = old_helper
        settings.NETWORK_VIA_SUDO = old_via_sudo
        settings.NETWORK_HELPER_TIMEOUT = old_timeout
        netmgr._call_helper = old_call
        netmgr._default_route_dev = old_route
        netmgr._notify = old_notify
        netmgr.reset_state()

    failed = [item for item in RESULTS if not item[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
