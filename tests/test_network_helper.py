#!/usr/bin/env python3
"""Unit tests for deploy/ethos-network; every nmcli/root operation is mocked."""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = ROOT / "deploy" / "ethos-network"
loader = importlib.machinery.SourceFileLoader("ethos_network", str(HELPER_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
assert spec is not None
_module = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = _module
loader.exec_module(_module)
helper: Any = _module

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _rejects(request, label):
    try:
        helper.handle_request(request)
    except helper.HelperError:
        check(f"rejects {label}", True)
        return
    check(f"rejects {label}", False, "no HelperError")


def main() -> int:
    source = HELPER_PATH.read_text(encoding="utf-8")
    check("helper has python shebang", source.startswith("#!/usr/bin/python3"))
    check("helper is executable", os.access(HELPER_PATH, os.X_OK))
    check("helper refuses non-root", "os.geteuid() != 0" in source)
    check("helper takes no arguments", "len(sys.argv) != 1" in source)
    check("helper reads bounded stdin", "MAX_REQUEST_BYTES" in source and "sys.stdin.buffer.read" in source)
    check("helper never puts psk in argv", '"psk"' not in source and "psk=" in source)
    check("argument-free sudoers contract documented", "argument-free" in source)

    # ── terse parsing + security mapping ───────────────────────────────
    check(
        "terse parser handles escaped colons/backslashes",
        helper._split_terse(r"*:Cafe\:Guest:77:WPA2") == ["*", "Cafe:Guest", "77", "WPA2"],
    )
    check("open network maps to open", helper._security_kind("--") == ("open", "Open"))
    check("WPA2 maps to wpa-psk", helper._security_kind("WPA2") == ("wpa-psk", "WPA2"))
    check("WPA3 maps to sae", helper._security_kind("WPA3") == ("sae", "WPA3"))
    check("mixed WPA2/WPA3 is wpa-psk", helper._security_kind("WPA2 WPA3") == ("wpa-psk", "WPA2/WPA3"))
    check("WEP is unsupported", helper._security_kind("WEP")[0] == "unsupported")
    check("802.1X is unsupported", helper._security_kind("WPA2 802.1X")[0] == "unsupported")

    # ── validation / request shape ─────────────────────────────────────
    check("accepts 32-byte SSID", helper._validate_ssid("a" * 32) == "a" * 32)
    for value, label in (
        ("", "empty SSID"),
        ("a" * 33, "33-char SSID"),
        ("bad\nssid", "newline SSID"),
        ("é" * 17, "33-byte UTF-8 SSID"),
    ):
        try:
            helper._validate_ssid(value)
            check(f"rejects {label}", False)
        except helper.HelperError:
            check(f"rejects {label}", True)
    check("accepts 8-char WPA password", helper._validate_password("12345678", "wpa-psk") == "12345678")
    check("accepts 64 hex WPA password", helper._validate_password("a" * 64, "wpa-psk") == "a" * 64)
    check("empty password passes validation (saved-profile path)", helper._validate_password("", "wpa-psk") == "")
    for value, label in (("short", "short WPA password"), ("x" * 64, "64 non-hex WPA password"), ("a\nb" * 4, "control char")):
        try:
            helper._validate_password(value, "wpa-psk")
            check(f"rejects {label}", False)
        except helper.HelperError:
            check(f"rejects {label}", True)
    try:
        helper._validate_password("secret123", "open")
        check("rejects password for open network", False)
    except helper.HelperError:
        check("rejects password for open network", True)

    _rejects({"action": "nope"}, "unknown action")
    _rejects({"action": "status", "extra": 1}, "extra request key")
    _rejects({"action": "connect_wifi", "ssid": "X", "security": "open"}, "missing password key")
    _rejects({"action": "prefer_uplink", "mode": "lan"}, "missing ssid key")
    _rejects({"action": "prefer_uplink", "mode": "lan", "ssid": "Cafe"}, "ssid in LAN mode")

    # ── fake NetworkManager + keyfile operations ───────────────────────
    old_dir = helper.NM_CONNECTIONS_DIR
    old_avail = helper._networkmanager_available
    old_devices = helper._devices
    old_nmcli = helper._nmcli
    old_active = helper._active_wifi_ssid
    tmpdir = Path(tempfile.mkdtemp(prefix="ethos-network-helper-"))
    helper.NM_CONNECTIONS_DIR = tmpdir

    calls = []
    state = {"fail_up": False, "wired_connected": True, "wifi_connected": False}

    def devices():
        return [
            {
                "device": "enp3s0",
                "type": "ethernet",
                "state": "connected" if state["wired_connected"] else "unavailable",
                "connected": state["wired_connected"],
                "connection": "Wired connection 1" if state["wired_connected"] else "",
            },
            {
                "device": "wlp2s0",
                "type": "wifi",
                "state": "connected" if state["wifi_connected"] else "disconnected",
                "connected": state["wifi_connected"],
                "connection": "ethos-wifi" if state["wifi_connected"] else "",
            },
        ]

    def fake_nmcli(args, *, timeout=30, check=True):
        calls.append(list(args))
        if args[:2] == ["connection", "up"] and state["fail_up"]:
            from types import SimpleNamespace

            res = SimpleNamespace(returncode=1, stdout="", stderr="Secrets were required, but not provided")
            if check:
                raise helper.HelperError("auth failed", "auth_failed")
            return res
        stdout = ""
        if args[:2] == ["device", "show"]:
            stdout = "IP4.ADDRESS[1]:192.168.1.50/24\n"
        return type("Result", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    helper._networkmanager_available = lambda: True
    helper._devices = devices
    helper._nmcli = fake_nmcli
    helper._active_wifi_ssid = lambda: (None, None)

    try:
        # status shape: available, wired/wifi present/connected, no secrets.
        status = helper.handle_request({"action": "status"})
        check(
            "status reports NetworkManager availability and device state",
            status["ok"] and status["available"] and status["backend"] == "networkmanager"
            and status["wired"]["present"] and status["wired"]["connected"]
            and status["wired"]["interface"] == "enp3s0"
            and status["wifi"]["present"] and not status["wifi"]["connected"],
            json.dumps(status),
        )

        # scan_wifi: dedupe, connected/saved flags, sort, unsupported mapping.
        fake_scan = (
            "*:Cafe\\:Guest:70:WPA2\n"
            " :Cafe\\:Guest:45:WPA2\n"
            " :OpenNet:55:--\n"
            " :WPA3Net:80:WPA3\n"
            " :OldWep:20:WEP\n"
            " ::60:WPA2\n"
        )
        saved_initial = tmpdir / "ethos-wifi-aaaaaaaaaaaa.nmconnection"
        saved_initial.write_text(
            "[connection]\nuuid=11111111-1111-1111-1111-111111111111\ntype=wifi\n\n"
            "[wifi]\nssid=Cafe:Guest\n",
            encoding="utf-8",
        )
        saved_initial.chmod(0o600)
        helper._nmcli = lambda args, **kw: (
            calls.append(list(args))
            or type("Result", (), {"returncode": 0, "stdout": fake_scan if "wifi" in args else "", "stderr": ""})()
        )
        scan = helper.handle_request({"action": "scan_wifi"})
        by_ssid = {item["ssid"]: item for item in scan["networks"]}
        check(
            "scan deduplicates SSIDs and keeps the best/active signal",
            len(scan["networks"]) == 4 and by_ssid["Cafe:Guest"]["signal"] == 70
            and by_ssid["Cafe:Guest"]["connected"] is True and by_ssid["Cafe:Guest"]["saved"] is True,
            json.dumps(scan),
        )
        check(
            "scan maps open/WPA2/WPA3/unsupported",
            by_ssid["OpenNet"]["security"] == "open"
            and by_ssid["Cafe:Guest"]["security"] == "wpa-psk"
            and by_ssid["WPA3Net"]["security"] == "sae"
            and by_ssid["OldWep"]["security"] == "unsupported",
            json.dumps(by_ssid),
        )

        # connect_wifi: keyfile mode/contents, no secret in argv/response.
        helper._nmcli = fake_nmcli
        calls.clear()
        password = "super-secret-1"
        response = helper.handle_request(
            {"action": "connect_wifi", "ssid": "Home WiFi", "security": "wpa-psk", "password": password}
        )
        profile_path = helper._profile_path("Home WiFi")
        profile_text = profile_path.read_text(encoding="utf-8") if profile_path.exists() else ""
        check("connect_wifi creates an EthOS keyfile", response.get("ok") and profile_path.is_file(), str(response))
        check("keyfile stores ssid/key-mgmt/psk", f"ssid=Home WiFi" in profile_text
              and "key-mgmt=wpa-psk" in profile_text and f"psk={password}" in profile_text, profile_text)
        check("keyfile is mode 0600", (profile_path.stat().st_mode & 0o777) == 0o600)
        check("connect_wifi sets preferred Wi-Fi options in keyfile",
              "autoconnect=true" in profile_text and "autoconnect-priority=100" in profile_text
              and "route-metric=50" in profile_text)
        check("password never appears in any nmcli argv",
              all(password not in " ".join(args) for args in calls))
        check("password never appears in the helper response", password not in json.dumps(response))
        check("connect_wifi activates the new profile by uuid",
              any(args[:3] == ["connection", "up", "uuid"] for args in calls), str(calls))
        check(
            "connect_wifi disables autoconnect on other EthOS profiles",
            any(
                args[:4] == ["connection", "modify", "uuid", "11111111-1111-1111-1111-111111111111"]
                and "connection.autoconnect" in args
                and "no" in args
                for args in calls
            ),
            str(calls),
        )

        # Saved profile reuse with empty password does not rewrite/need psk in argv.
        before = profile_path.read_text(encoding="utf-8")
        calls.clear()
        helper.handle_request({"action": "connect_wifi", "ssid": "Home WiFi", "security": "wpa-psk", "password": ""})
        check("saved profile reconnects with an empty password",
              profile_path.read_text(encoding="utf-8") == before
              and any(args[:3] == ["connection", "up", "uuid"] for args in calls))
        try:
            helper.handle_request(
                {"action": "connect_wifi", "ssid": "Never Saved", "security": "wpa-psk", "password": ""}
            )
            check("empty password for a new network is rejected", False)
        except helper.HelperError:
            check("empty password for a new network is rejected", True)

        # Open + WPA3 keyfiles.
        helper.handle_request({"action": "connect_wifi", "ssid": "OpenNet", "security": "open", "password": ""})
        open_text = helper._profile_path("OpenNet").read_text(encoding="utf-8")
        check("open profile has no wifi-security/psk", "psk=" not in open_text and "wifi-security" not in open_text)
        helper.handle_request({"action": "connect_wifi", "ssid": "WPA3Net", "security": "sae", "password": "sae-secret-9"})
        sae_text = helper._profile_path("WPA3Net").read_text(encoding="utf-8")
        check("WPA3 profile uses key-mgmt=sae", "key-mgmt=sae" in sae_text)

        # Failed auth rollback restores previous keyfile.
        old_password = "old-secret-1"
        helper._nmcli = fake_nmcli
        helper.handle_request(
            {"action": "connect_wifi", "ssid": "Cafe", "security": "wpa-psk", "password": old_password}
        )
        cafe_path = helper._profile_path("Cafe")
        old_text = cafe_path.read_text(encoding="utf-8")
        state["fail_up"] = True
        try:
            helper.handle_request(
                {"action": "connect_wifi", "ssid": "Cafe", "security": "wpa-psk", "password": "wrong-secret-2"}
            )
            check("bad password surfaces an auth error", False)
        except helper.HelperError as exc:
            check("bad password surfaces an auth error", exc.error_code == "auth_failed", exc.error_code)
        state["fail_up"] = False
        check("failed connect restores the previous keyfile",
              cafe_path.read_text(encoding="utf-8") == old_text and "wrong-secret-2" not in old_text)
        check("failed connect reloads NetworkManager", any(args[:2] == ["connection", "reload"] for args in calls))

        # prefer_uplink LAN: requires wired active, disconnects only Wi-Fi.
        state["wired_connected"] = False
        calls.clear()
        try:
            helper.handle_request({"action": "prefer_uplink", "mode": "lan", "ssid": None})
            check("LAN preference refuses when wired is down", False)
        except helper.HelperError as exc:
            check("LAN preference refuses when wired is down", exc.error_code == "lan_unavailable")
        check("LAN refusal does not disconnect Wi-Fi",
              not any(args[:2] == ["device", "disconnect"] for args in calls))
        state["wired_connected"] = True
        state["wifi_connected"] = True
        helper._active_wifi_ssid = lambda: ("Home WiFi", 70)
        calls.clear()
        response = helper.handle_request({"action": "prefer_uplink", "mode": "lan", "ssid": None})
        check("LAN preference succeeds with wired active", response.get("ok") and response.get("preferred") == "lan")
        check("LAN preference disconnects only the Wi-Fi device",
              ["device", "disconnect", "wlp2s0"] in calls
              and not any(args[:2] == ["device", "disconnect"] and args[2] == "enp3s0" for args in calls),
              str(calls))
        check("LAN preference sets EthOS profiles autoconnect=no",
              sum("connection.autoconnect" in args for args in calls) >= 1)

        # prefer_uplink Wi-Fi: saved profile required, LAN stays up.
        state["wifi_connected"] = False
        calls.clear()
        response = helper.handle_request({"action": "prefer_uplink", "mode": "wifi", "ssid": "Home WiFi"})
        check("Wi-Fi preference activates a saved profile",
              response.get("ok") and any(args[:3] == ["connection", "up", "uuid"] for args in calls), str(calls))
        check("Wi-Fi preference never disconnects LAN",
              not any(args[:2] == ["device", "disconnect"] for args in calls))
        try:
            helper.handle_request({"action": "prefer_uplink", "mode": "wifi", "ssid": "Missing"})
            check("Wi-Fi preference rejects an unknown SSID", False)
        except helper.HelperError as exc:
            check("Wi-Fi preference rejects an unknown SSID", exc.error_code == "not_saved")

        # Unavailable NetworkManager path.
        helper._networkmanager_available = lambda: False
        unavailable = helper.handle_request({"action": "status"})
        check(
            "status reports unavailable without NetworkManager",
            unavailable.get("ok") and unavailable.get("available") is False
            and unavailable.get("backend") == "unavailable" and "NetworkManager" in unavailable.get("reason", ""),
            json.dumps(unavailable),
        )
        for request, label in (
            ({"action": "scan_wifi"}, "scan"),
            ({"action": "connect_wifi", "ssid": "X", "security": "open", "password": ""}, "connect"),
            ({"action": "prefer_uplink", "mode": "lan", "ssid": None}, "prefer"),
        ):
            try:
                helper.handle_request(request)
                check(f"{label} returns unavailable without NetworkManager", False)
            except helper.HelperError as exc:
                check(f"{label} returns unavailable without NetworkManager", exc.error_code == "unavailable")
    finally:
        helper.NM_CONNECTIONS_DIR = old_dir
        helper._networkmanager_available = old_avail
        helper._devices = old_devices
        helper._nmcli = old_nmcli
        helper._active_wifi_ssid = old_active

    failed = [item for item in results if not item[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
