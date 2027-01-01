#!/usr/bin/env python3
"""Playwright tests for the Network LAN/Wi-Fi UI, with mocked API responses.

Runs against the static frontend served from a throwaway local HTTP server;
all `/api/*` calls are intercepted with `page.route`, so no NAS instance or
NetworkManager is required. Auto-skips when Playwright/Chromium is unavailable.
"""

import base64
import json
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_wait import wait_for_js  # noqa: E402  (CSP-safe polling helper)

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str) -> str:
    def enc(obj):
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{enc({'alg': 'none', 'typ': 'JWT'})}.{enc({'role': role, 'username': role, 'exp': 4102444800})}.sig"


def _serving_handler():
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(ROOT / "frontend"), **kwargs)

        def log_message(self, *args, **kwargs):
            pass

    return Handler


def _initial_state():
    conn = {
        "available": True,
        "backend": "networkmanager",
        "reason": None,
        "preferred": "lan",
        "last_ssid": "Home WiFi",
        "active_uplink": "lan",
        "wired": {
            "present": True,
            "connected": True,
            "interface": "enp3s0",
            "ipv4": "192.168.1.50",
            "connection": "Wired connection 1",
        },
        "wifi": {
            "present": True,
            "connected": False,
            "interface": "wlp2s0",
            "ssid": None,
            "signal": None,
            "ipv4": None,
            "connection": None,
        },
    }
    scan = {
        "available": True,
        "backend": "networkmanager",
        "reason": None,
        "scanned_at": "2026-12-25T10:00:00Z",
        "cached": False,
        "networks": [
            {
                "ssid": "OpenNet",
                "signal": 52,
                "security": "open",
                "security_label": "Open",
                "connected": False,
                "saved": False,
            },
            {
                "ssid": "Home WiFi",
                "signal": 71,
                "security": "wpa-psk",
                "security_label": "WPA2",
                "connected": False,
                "saved": True,
            },
            {
                "ssid": "SecureNet",
                "signal": 88,
                "security": "wpa-psk",
                "security_label": "WPA2",
                "connected": False,
                "saved": False,
            },
            {
                "ssid": "OldWep",
                "signal": 30,
                "security": "unsupported",
                "security_label": "WEP",
                "connected": False,
                "saved": False,
            },
        ],
    }
    peers = {
        "available": True,
        "reason": None,
        "scanned_at": 1798211144.0,
        "cached": False,
        "peers": [
            {
                "hostname": "nas-box",
                "address": "192.168.1.50",
                "port": 9000,
                "url": "http://192.168.1.50:9000",
                "version": "2.59.0",
                "self": True,
            },
            {
                "hostname": "qwen4",
                "address": "192.168.1.119",
                "port": 9000,
                "url": "http://192.168.1.119:9000",
                "version": "2.58.0",
                "self": False,
            },
        ],
    }
    bonds = [{"name": "bond0", "mode": "active-backup", "slaves": ["eth0", "eth1"], "mtu": 1500}]
    vlans = [{"name": "vlan100", "parent": "eth0", "vid": 100, "mtu": 1500}]
    routes = [{"id": "r1", "dst": "10.0.0.0/24", "gateway": "192.168.1.1", "dev": "eth0"}]
    qos = [{"interface": "enp3s0", "rate_mbit": 100, "active": True}]
    return {
        "conn": conn,
        "scan": scan,
        "peers": peers,
        "bonds": bonds,
        "vlans": vlans,
        "routes": routes,
        "qos": qos,
        "fail_scan": False,
        "saved_fail_once": set(),
    }


def _state_after_connect(state, ssid, security):
    conn = state["conn"]
    conn["preferred"] = "wifi"
    conn["last_ssid"] = ssid
    conn["active_uplink"] = "wifi"
    conn["wifi"] = {
        **conn["wifi"],
        "connected": True,
        "ssid": ssid,
        "signal": 80,
        "ipv4": "192.168.1.70",
        "connection": "ethos-wifi",
    }
    for network in state["scan"]["networks"]:
        network["connected"] = network["ssid"] == ssid
    if ssid == "SecureNet" and ssid not in [n["ssid"] for n in state["scan"]["networks"]]:
        state["scan"]["networks"].append(
            {
                "ssid": ssid,
                "signal": 80,
                "security": security,
                "security_label": "WPA2" if security == "wpa-psk" else "Open",
                "connected": True,
                "saved": True,
            }
        )
    else:
        for network in state["scan"]["networks"]:
            if network["ssid"] == ssid:
                network["saved"] = True


def _install_routes(page, state, role="admin", requests=None):
    requests = requests if requests is not None else []

    def handle(route):
        request = route.request
        url = request.url
        path = "/" + url.split("/", 3)[3].split("?", 1)[0] if "://" in url and url.count("/") >= 3 else url
        method = request.method
        body: dict = {}
        if method in ("POST", "PUT", "PATCH"):
            try:
                body = json.loads(request.post_data or "{}")
            except Exception:
                body = {}
        requests.append({"method": method, "path": path, "url": url, "body": body})

        def ok(payload, status=200):
            route.fulfill(
                status=status,
                content_type="application/json",
                body=json.dumps(payload),
            )

        if path == "/api/auth/me":
            return ok({"username": role, "role": role})
        if path == "/api/network/connectivity":
            return ok(state["conn"])
        if path == "/api/network/interfaces":
            return ok(
                {
                    "interfaces": [
                        {
                            "name": "enp3s0",
                            "status": "up",
                            "ipv4": "192.168.1.50",
                            "mac": "aa:bb:cc:dd:ee:ff",
                            "speed_mbps": 1000,
                            "bytes_recv": 1000,
                            "bytes_sent": 500,
                            "bytes_recv_human": "1.0 KB",
                            "bytes_sent_human": "500 B",
                        }
                    ],
                    "total": 1,
                }
            )
        if path == "/api/network/status":
            return ok({"gateway": {"ip": "192.168.1.1", "interface": "enp3s0"}, "dns_servers": ["1.1.1.1"]})
        if path == "/api/network/stats/history":
            return ok({"samples": []})
        if path == "/api/network/traffic/devices":
            return ok(
                {
                    "devices": [
                        {"ip": "192.168.1.10", "mac": "aa:bb:cc:dd:ee:11", "rx_total": 123456, "tx_total": 654321},
                        {"ip": "192.168.1.20", "mac": "aa:bb:cc:dd:ee:22", "rx_total": 200000, "tx_total": 100000},
                    ],
                    "shares": [
                        {"name": "share1", "rx_total": 50000, "tx_total": 60000},
                        {"name": "share2", "rx_total": 40000, "tx_total": 30000},
                    ],
                    "samples_count": 5,
                    "now": 1700000000,
                }
            )
        if path == "/api/network/traffic/shares":
            return ok(
                {
                    "shares": [
                        {"name": "share1", "rx_total": 50000, "tx_total": 60000},
                        {"name": "share2", "rx_total": 40000, "tx_total": 30000},
                    ],
                    "samples_count": 5,
                    "now": 1700000000,
                }
            )
        if path == "/api/network/peers":
            return ok(state["peers"])
        if path == "/api/network/bonds":
            return ok({"bonds": state.get("bonds", [])})
        if path.startswith("/api/network/bonds/"):
            name = path.split("/")[-1]
            state["bonds"] = [b for b in state.get("bonds", []) if b["name"] != name]
            return ok({})
        if path == "/api/network/vlans":
            return ok({"vlans": state.get("vlans", [])})
        if path.startswith("/api/network/vlans/"):
            name = path.split("/")[-1]
            state["vlans"] = [v for v in state.get("vlans", []) if v["name"] != name]
            return ok({})
        if path == "/api/network/routes":
            return ok({"routes": state.get("routes", [])})
        if path.startswith("/api/network/routes/"):
            rid = path.split("/")[-1]
            state["routes"] = [r for r in state.get("routes", []) if r["id"] != rid]
            return ok({})
        if path == "/api/network/qos":
            return ok({"interfaces": state.get("qos", [])})
        if path.startswith("/api/network/qos/"):
            iface = path.split("/")[-1]
            if method == "PUT":
                rate = body.get("rate_mbit")
                qos_list = state.setdefault("qos", [])
                existing = next((i for i in qos_list if i["interface"] == iface), None)
                if existing:
                    existing["rate_mbit"] = rate
                else:
                    qos_list.append({"interface": iface, "rate_mbit": rate, "active": True})
                return ok({"interface": iface, "rate_mbit": rate})
            if method == "DELETE":
                qos_list = state.setdefault("qos", [])
                state["qos"] = [i for i in qos_list if i["interface"] != iface]
                return ok({"interface": iface, "removed": True})
        if path == "/api/network/wifi/networks":
            if state["fail_scan"]:
                return ok({"detail": "Scan failed"}, status=503)
            return ok(state["scan"])
        if path == "/api/network/wifi/connect":
            ssid = body.get("ssid")
            if body.get("password") == "wrongpass":
                return ok({"detail": "Wrong password"}, status=400)
            if ssid in state["saved_fail_once"]:
                state["saved_fail_once"].remove(ssid)
                return ok({"detail": "Wi-Fi password rejected"}, status=400)
            _state_after_connect(state, ssid, body.get("security", "wpa-psk"))
            return ok(state["conn"])
        if path == "/api/network/uplink":
            mode = body.get("mode")
            if mode == "lan":
                if not state["conn"]["wired"]["connected"]:
                    return ok({"detail": "LAN is not connected"}, status=409)
                state["conn"]["preferred"] = "lan"
                state["conn"]["active_uplink"] = "lan"
                state["conn"]["wifi"]["connected"] = False
                state["conn"]["wifi"]["ssid"] = None
                for network in state["scan"]["networks"]:
                    network["connected"] = False
            elif mode == "wifi":
                ssid = body.get("ssid") or state["conn"]["last_ssid"]
                if not ssid:
                    return ok({"detail": "No saved Wi-Fi network"}, status=409)
                _state_after_connect(state, ssid, "wpa-psk")
            return ok(state["conn"])
        if path.startswith("/api/notifications"):
            return ok({"notifications": [], "unread": 0})
        if path.startswith("/api/"):
            return ok({})
        return route.continue_()

    page.route("**/api/**", handle)


def _open_network(page, base, state, role="admin", requests=None):
    _install_routes(page, state, role=role, requests=requests)
    page.add_init_script(f"localStorage.setItem('token', {json.dumps(_token(role))});")
    page.goto(base, wait_until="domcontentloaded")
    wait_for_js(page, "typeof window.openApp === 'function'", timeout=15000)
    page.evaluate("window.openApp('network')")
    page.wait_for_selector('[data-testid="sec-tab-overview"]', timeout=15000)


def _reload_network(page):
    page.reload(wait_until="domcontentloaded")
    wait_for_js(page, "typeof window.openApp === 'function'", timeout=15000)
    page.evaluate("window.openApp('network')")
    page.wait_for_selector('[data-testid="sec-tab-overview"]', timeout=15000)


def _load_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [SKIP] playwright not installed")
        return None
    return sync_playwright


def _launch_browser(playwright):
    try:
        return playwright.chromium.launch(headless=True, args=["--no-sandbox"])
    except Exception as exc:
        print(f"  [SKIP] chromium unavailable ({str(exc).splitlines()[0][:120]}…)")
        return None


def main() -> int:
    sync_playwright = _load_playwright()
    if sync_playwright is None:
        return 77

    server = ThreadingHTTPServer(("127.0.0.1", 0), _serving_handler())
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = _launch_browser(p)
            if browser is None:
                return 77
            try:
                # ── Admin: LAN/Wi-Fi panels, uplink switch, modal, direct connect ──
                state = _initial_state()
                requests = []
                ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                _open_network(page, base, state, requests=requests)

                # Top talkers panel checks
                check(
                    "top talkers card rendered",
                    page.locator('[data-testid="net-top-talkers-card"]').count() == 1,
                )
                check(
                    "top talkers window buttons present",
                    page.locator('[data-testid="net-top-talkers-win-60"]').count() == 1
                    and page.locator('[data-testid="net-top-talkers-win-1440"]').count() == 1
                    and page.locator('[data-testid="net-top-talkers-win-10080"]').count() == 1,
                )
                # Verify default window is 1 h
                cls = page.locator('[data-testid="net-top-talkers-win-60"]').first.get_attribute("class") or ""
                check(
                    "top talkers default window highlighted",
                    "primary" in cls,
                )
                # Wait for data to load
                wait_for_js(
                    page,
                    "() => document.querySelector('[data-testid=\"net-top-devices-table\"]') !== null",
                    timeout=15000,
                )
                check(
                    "top devices table rendered",
                    page.locator('[data-testid="net-top-devices-table"]').count() == 1,
                )
                check(
                    "top shares table rendered",
                    page.locator('[data-testid="net-top-shares-table"]').count() == 1,
                )

                # Navigate to Interfaces section for uplink checks
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-card"]', timeout=15000)

                active = page.locator('[data-testid="net-uplink-active"]').inner_text()
                preferred = page.locator('[data-testid="net-uplink-preferred"]').inner_text()
                check(
                    "admin sees Connection mode and current uplink",
                    "LAN" in active and "LAN" in preferred,
                    f"{active} / {preferred}",
                )
                check(
                    "LAN fallback note is visible",
                    "LAN remains connected as fallback while Wi-Fi is preferred."
                    in page.locator('[data-testid="net-uplink-fallback-note"]').inner_text(),
                )
                check(
                    "Stay on LAN is disabled when already preferring active LAN",
                    page.locator('[data-testid="net-uplink-lan"]').is_disabled(),
                )
                check(
                    "Use Wi-Fi button names the last saved network",
                    "Home WiFi" in page.locator('[data-testid="net-uplink-wifi"]').inner_text()
                    and page.locator('[data-testid="net-uplink-wifi"]').is_enabled(),
                )
                # Navigate to Wi-Fi section
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=15000)
                check(
                    "initial scan calls refresh=1",
                    any(r["path"] == "/api/network/wifi/networks" and "refresh=1" in r["url"] for r in requests),
                )
                rows = page.locator('[data-testid^="net-wifi-row-"]')
                check("Wi-Fi list renders all scanned networks", rows.count() == 4, str(rows.count()))
                body_text = page.locator('[data-testid="net-wifi-card"]').inner_text()
                check(
                    "Wi-Fi table shows security and saved badge",
                    "WPA2" in body_text and "Saved" in body_text and "Open" in body_text,
                )
                check(
                    "Unsupported network has disabled button",
                    page.locator('[data-testid="net-wifi-unsupported-OldWep"]').is_disabled(),
                )

                # Navigate back to Interfaces for uplink switch
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-card"]', timeout=15000)

                # Switch preferred uplink to Wi-Fi (uses last_ssid).
                page.click('[data-testid="net-uplink-wifi"]')
                wait_for_js(
                    page,
                    "document.querySelector('[data-testid=\"net-uplink-active\"]')?.textContent?.includes('Wi-Fi')",
                    timeout=10000,
                )
                uplink_req = [r for r in requests if r["path"] == "/api/network/uplink"]
                check(
                    "Use Wi-Fi posts mode=wifi with saved SSID",
                    uplink_req and uplink_req[-1]["body"] == {"mode": "wifi", "ssid": "Home WiFi"},
                    str(uplink_req),
                )
                check(
                    "After switching, Stay on LAN is enabled and Wi-Fi button disabled",
                    page.locator('[data-testid="net-uplink-lan"]').is_enabled()
                    and page.locator('[data-testid="net-uplink-wifi"]').is_disabled(),
                )
                page.click('[data-testid="net-uplink-lan"]')
                wait_for_js(
                    page,
                    "document.querySelector('[data-testid=\"net-uplink-active\"]')?.textContent?.includes('LAN')",
                    timeout=10000,
                )
                uplink_req = [r for r in requests if r["path"] == "/api/network/uplink"]
                check("Stay on LAN posts mode=lan", uplink_req[-1]["body"] == {"mode": "lan"}, str(uplink_req[-1]))

                # Navigate to Wi-Fi for password modal tests
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=15000)

                # Password modal: validation, then success.
                page.click('[data-testid="net-wifi-connect-SecureNet"]')
                page.wait_for_selector('[data-testid="net-wifi-password-input"]', timeout=10000)
                check(
                    "secured network opens a password modal",
                    page.locator('[data-testid="net-wifi-password-input"]').get_attribute("type") == "password",
                )
                page.fill('[data-testid="net-wifi-password-input"]', "short")
                page.click('[data-testid="modal-form-ok"]')
                page.wait_for_selector("[data-modal-error]", timeout=5000)
                check(
                    "short password is rejected inline without calling API",
                    not any(r["path"] == "/api/network/wifi/connect" for r in requests),
                )
                page.fill('[data-testid="net-wifi-password-input"]', "correct-horse-1")
                page.click('[data-testid="modal-form-ok"]')
                # Navigate back to Interfaces to verify uplink change
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-card"]', timeout=10000)
                wait_for_js(
                    page,
                    "document.querySelector('[data-testid=\"net-uplink-active\"]')?.textContent?.includes('SecureNet')",
                    timeout=10000,
                )
                connect_req = [r for r in requests if r["path"] == "/api/network/wifi/connect"]
                check(
                    "modal submit posts ssid/security/password once",
                    connect_req
                    and connect_req[-1]["body"]
                    == {
                        "ssid": "SecureNet",
                        "password": "correct-horse-1",
                        "security": "wpa-psk",
                    },
                    str(connect_req),
                )
                check(
                    "password modal closes on success",
                    page.locator('[data-testid="net-wifi-password-input"]').count() == 0,
                )

                # Open network: direct connect without a modal.
                state["conn"]["preferred"] = "lan"
                state["conn"]["active_uplink"] = "lan"
                _reload_network(page)
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=10000)
                before = len([r for r in requests if r["path"] == "/api/network/wifi/connect"])
                page.click('[data-testid="net-wifi-connect-OpenNet"]')
                # Navigate to Interfaces to verify uplink change
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-card"]', timeout=10000)
                wait_for_js(
                    page,
                    "document.querySelector('[data-testid=\"net-uplink-active\"]')?.textContent?.includes('OpenNet')",
                    timeout=10000,
                )
                after = [r for r in requests if r["path"] == "/api/network/wifi/connect"]
                check(
                    "open network connects directly with empty password and no modal",
                    len(after) == before + 1
                    and after[-1]["body"] == {"ssid": "OpenNet", "password": "", "security": "open"},
                    str(after[-1]),
                )
                check(
                    "open connect did not open password modal",
                    page.locator('[data-testid="net-wifi-password-input"]').count() == 0,
                )

                # Saved network auth failure → retry modal with note.
                state["conn"]["preferred"] = "lan"
                state["conn"]["active_uplink"] = "lan"
                state["saved_fail_once"].add("RetryNet")
                state["scan"]["networks"].append(
                    {
                        "ssid": "RetryNet",
                        "signal": 60,
                        "security": "wpa-psk",
                        "security_label": "WPA2",
                        "connected": False,
                        "saved": True,
                    }
                )
                _reload_network(page)
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=10000)
                page.click('[data-testid="net-wifi-connect-RetryNet"]')
                page.wait_for_selector('[data-testid="net-wifi-password-retry-note"]', timeout=10000)
                check(
                    "failed saved-password connect opens retry modal",
                    "rejected" in page.locator('[data-testid="net-wifi-password-retry-note"]').inner_text(),
                )
                page.fill('[data-testid="net-wifi-password-input"]', "new-password-9")
                page.click('[data-testid="modal-form-ok"]')
                # Navigate to Interfaces to verify uplink change
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-card"]', timeout=10000)
                wait_for_js(
                    page,
                    "document.querySelector('[data-testid=\"net-uplink-active\"]')?.textContent?.includes('RetryNet')",
                    timeout=10000,
                )
                retry_reqs = [
                    r
                    for r in requests
                    if r["path"] == "/api/network/wifi/connect" and r["body"].get("ssid") == "RetryNet"
                ]
                check(
                    "retry modal submits the new password",
                    len(retry_reqs) == 2 and retry_reqs[-1]["body"]["password"] == "new-password-9",
                )

                # Scan failure and retry.
                state["fail_scan"] = True
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=10000)
                page.click('[data-testid="net-wifi-scan"]')
                page.wait_for_selector('[data-testid="net-wifi-error"]', timeout=10000)
                check(
                    "scan failure leaves visible error and retry",
                    page.locator('[data-testid="net-wifi-retry"]').count() == 1,
                )
                state["fail_scan"] = False
                page.click('[data-testid="net-wifi-retry"]')
                page.wait_for_selector('[data-testid="net-wifi-table"]', timeout=10000)

                # Unavailable NetworkManager state.
                state["conn"] = {
                    "available": False,
                    "backend": "unavailable",
                    "reason": "NetworkManager is not available on this host",
                    "preferred": "lan",
                    "last_ssid": None,
                    "active_uplink": "none",
                    "wired": {
                        "present": False,
                        "connected": False,
                        "interface": None,
                        "ipv4": None,
                        "connection": None,
                    },
                    "wifi": {
                        "present": False,
                        "connected": False,
                        "interface": None,
                        "ssid": None,
                        "signal": None,
                        "ipv4": None,
                        "connection": None,
                    },
                }
                state["scan"] = {
                    "available": False,
                    "backend": "unavailable",
                    "reason": "NetworkManager is not available on this host",
                    "networks": [],
                }
                _reload_network(page)
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-unavailable"]', timeout=10000)
                # Navigate to Wi-Fi to check disabled state
                page.click('[data-testid="sec-tab-wifi"]')
                page.wait_for_selector('[data-testid="net-wifi-card"]', timeout=10000)
                check(
                    "unavailable host shows message instead of fake controls",
                    page.locator('[data-testid="net-wifi-scan"]').is_disabled()
                    and page.locator('[data-testid="net-wifi-table"]').count() == 0,
                )
                # Navigate back to Interfaces to read unavailable message
                page.click('[data-testid="sec-tab-interfaces"]')
                page.wait_for_selector('[data-testid="net-uplink-unavailable"]', timeout=10000)
                unavailable_text = page.locator('[data-testid="net-uplink-unavailable"]').inner_text()
                check(
                    "unavailable message mentions systemd-networkd/NetworkManager",
                    "NetworkManager" in unavailable_text and "systemd-networkd" in unavailable_text,
                    unavailable_text,
                )
                check("no unexpected JS errors in admin flow", not errors, str(errors[:3]))
                ctx.close()

                # ── Non-admin read-only view ────────────────────────────────
                state_user = _initial_state()
                user_requests = []
                ctx_user = browser.new_context(viewport={"width": 1280, "height": 900})
                page_user = ctx_user.new_page()
                user_errors = []
                page_user.on("pageerror", lambda error: user_errors.append(str(error)))
                _open_network(page_user, base, state_user, role="user", requests=user_requests)
                # Navigate to Interfaces for uplink read-only check
                page_user.click('[data-testid="sec-tab-interfaces"]')
                page_user.wait_for_selector('[data-testid="net-uplink-card"]', timeout=10000)
                check(
                    "non-admin sees read-only uplink note and no action buttons",
                    page_user.locator('[data-testid="net-uplink-readonly"]').count() == 1
                    and page_user.locator('[data-testid="net-uplink-lan"]').count() == 0
                    and page_user.locator('[data-testid="net-uplink-wifi"]').count() == 0,
                )
                # Navigate to Wi-Fi for read-only check
                page_user.click('[data-testid="sec-tab-wifi"]')
                page_user.wait_for_selector('[data-testid="net-wifi-readonly"]', timeout=10000)
                check(
                    "non-admin sees read-only Wi-Fi note, no scan/connect buttons",
                    page_user.locator('[data-testid="net-wifi-scan"]').count() == 0
                    and page_user.locator('[data-testid^="net-wifi-connect-"]').count() == 0,
                )
                check(
                    "non-admin UI never requests the admin scan endpoint",
                    not any(r["path"] == "/api/network/wifi/networks" for r in user_requests),
                )
                check("no unexpected JS errors in non-admin flow", not user_errors, str(user_errors[:3]))
                ctx_user.close()

                # ── EthOS servers card (mDNS peer discovery, #498) ─────────
                state_peers = _initial_state()
                peers_requests = []
                ctx_peers = browser.new_context(viewport={"width": 1440, "height": 1000})
                page_peers = ctx_peers.new_page()
                peers_errors = []
                page_peers.on("pageerror", lambda error: peers_errors.append(str(error)))
                _open_network(page_peers, base, state_peers, requests=peers_requests)
                page_peers.wait_for_selector('[data-testid="net-peer-row"]', timeout=10000)
                peers_text = page_peers.locator('[data-testid="net-peers-card"]').inner_text()
                check(
                    "EthOS servers card lists peers and marks own server",
                    "This server" in peers_text and "nas-box" in peers_text and "qwen4" in peers_text,
                    peers_text[:200],
                )
                peer_link = page_peers.locator('[data-testid="net-peer-link"]').first.get_attribute("href")
                check("peer URL is a clickable http link", peer_link == "http://192.168.1.50:9000", str(peer_link))
                check("peer version tag is shown", "v2.58.0" in peers_text)
                page_peers.click('[data-testid="net-peers-refresh"]')
                wait_for_js(
                    page_peers,
                    "performance.getEntriesByType('resource').some((e) => e.name.includes('/api/network/peers?refresh=1'))",
                    timeout=10000,
                )
                check(
                    "Refresh button re-queries peers with refresh=1",
                    any(r["path"] == "/api/network/peers" and "refresh=1" in r["url"] for r in peers_requests),
                    str([r["url"] for r in peers_requests if "peers" in r["path"]]),
                )

                # Empty state.
                state_peers["peers"]["peers"] = []
                _reload_network(page_peers)
                page_peers.wait_for_selector('[data-testid="net-peers-empty"]', timeout=10000)
                empty_text = page_peers.locator('[data-testid="net-peers-empty"]').inner_text()
                check(
                    "empty state explains link-local mDNS limitation",
                    "No other EthOS servers" in empty_text and "VLAN" in empty_text,
                    empty_text[:200],
                )

                # Unavailable state (no avahi/D-Bus).
                state_peers["peers"] = {
                    "available": False,
                    "reason": "avahi-browse is not installed on this server",
                    "peers": [],
                }
                _reload_network(page_peers)
                page_peers.wait_for_selector('[data-testid="net-peers-unavailable"]', timeout=10000)
                unavailable_peers_text = page_peers.locator('[data-testid="net-peers-unavailable"]').inner_text()
                check(
                    "unavailable state shows the reason, not raw avahi output",
                    "avahi-browse is not installed" in unavailable_peers_text,
                    unavailable_peers_text[:200],
                )
                check("no unexpected JS errors in peers flow", not peers_errors, str(peers_errors[:3]))
                ctx_peers.close()

                # ── Bonds/VLANs/Routes UI ───────────────────────────────────
                state_adv = _initial_state()
                adv_requests = []
                ctx_adv = browser.new_context(viewport={"width": 1440, "height": 1000})
                page_adv = ctx_adv.new_page()
                adv_errors = []
                page_adv.on("pageerror", lambda e: adv_errors.append(str(e)))
                _open_network(page_adv, base, state_adv, requests=adv_requests)
                page_adv.click('[data-testid="sec-tab-advanced"]')
                page_adv.wait_for_selector('[data-testid="net-bonds-card"]', timeout=10000)
                check("admin sees Add bond button", page_adv.locator("#netBondsAdd").count() == 1)
                check("admin sees Add VLAN button", page_adv.locator("#netVlansAdd").count() == 1)
                check("admin sees Add route button", page_adv.locator("#netRoutesAdd").count() == 1)
                check("bond row has Delete button", page_adv.locator('[data-action="bond-delete"]').count() == 1)
                check("vlan row has Delete button", page_adv.locator('[data-action="vlan-delete"]').count() == 1)
                check("route row has Delete button", page_adv.locator('[data-action="route-delete"]').count() == 1)
                # non-admin
                state_user_adv = _initial_state()
                user_requests_adv = []
                ctx_user_adv = browser.new_context(viewport={"width": 1280, "height": 900})
                page_user_adv = ctx_user_adv.new_page()
                user_errors_adv = []
                page_user_adv.on("pageerror", lambda e: user_errors_adv.append(str(e)))
                _open_network(page_user_adv, base, state_user_adv, role="user", requests=user_requests_adv)
                page_user_adv.click('[data-testid="sec-tab-advanced"]')
                page_user_adv.wait_for_selector('[data-testid="net-bonds-card"]', timeout=10000)
                check("non-admin does not see Add bond button", page_user_adv.locator("#netBondsAdd").count() == 0)
                check(
                    "non-admin does not see Delete buttons",
                    page_user_adv.locator('[data-action="bond-delete"]').count() == 0,
                )
                check(
                    "no unexpected JS errors in advanced UI flow",
                    not adv_errors and not user_errors_adv,
                    str((adv_errors + user_errors_adv)[:3]),
                )
                ctx_adv.close()
                ctx_user_adv.close()

                # ── Mobile layout ───────────────────────────────────────────
                state_mobile = _initial_state()
                state_mobile["conn"]["preferred"] = "wifi"
                state_mobile["conn"]["active_uplink"] = "wifi"
                state_mobile["conn"]["wifi"] = {
                    **state_mobile["conn"]["wifi"],
                    "connected": True,
                    "ssid": "Home WiFi",
                    "signal": 71,
                    "ipv4": "192.168.1.70",
                    "connection": "ethos-wifi",
                }
                for network in state_mobile["scan"]["networks"]:
                    network["connected"] = network["ssid"] == "Home WiFi"
                ctx_mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True)
                page_mobile = ctx_mobile.new_page()
                mobile_errors = []
                page_mobile.on("pageerror", lambda error: mobile_errors.append(str(error)))
                _open_network(page_mobile, base, state_mobile, requests=[])
                page_mobile.click('[data-testid="sec-tab-wifi"]')
                page_mobile.wait_for_selector('[data-testid="net-wifi-table"]', timeout=10000)
                overflow = page_mobile.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                check("mobile 390px layout has no horizontal overflow", overflow <= 1, f"overflow={overflow}")
                # Navigate to Interfaces to check uplink
                page_mobile.click('[data-testid="sec-tab-interfaces"]')
                page_mobile.wait_for_selector('[data-testid="net-uplink-card"]', timeout=10000)
                check(
                    "mobile shows active Wi-Fi uplink",
                    "Home WiFi" in page_mobile.locator('[data-testid="net-uplink-active"]').inner_text(),
                )
                check("no unexpected JS errors in mobile flow", not mobile_errors, str(mobile_errors[:3]))
                # Navigate to Advanced for QoS card
                page_mobile.click('[data-testid="sec-tab-advanced"]')
                page_mobile.wait_for_selector('[data-testid="net-qos-card"]', timeout=10000)
                # QoS card presence
                check(
                    "QoS card is present for admin",
                    page_mobile.locator('[data-testid="net-qos-card"]').count() > 0,
                )
                ctx_mobile.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()

    failed = [item for item in RESULTS if not item[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
