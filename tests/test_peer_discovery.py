#!/usr/bin/env python3
"""Offline tests for EthOS peer discovery (#498): avahi-browse parser, service
fallback/cache behaviour and the GET /api/network/peers endpoint (mocked).

No avahi, no D-Bus and no network required — subprocess.run is monkeypatched.
"""

import base64
import hmac
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="ethos-peers-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp
os.environ.setdefault("ETHOS_TEST_PASSWORD", "x")
os.environ["ETHOS_JWT_SECRET"] = "peers-test-secret"

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)
SECRET = "peers-test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import peer_discovery_service as pds  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


SAMPLE_OUTPUT = """\
+;eth0;IPv4;nas-box;_ethos._tcp;local
  hostname = [nas-box.local]
  address = [192.168.50.215]
  port = [9000]
  txt = ["version=2.59.0" "api=/api"]
+;wlan0;IPv4;qwen4;_ethos._tcp;local
  hostname = [qwen4.local]
  address = [192.168.50.119 10.0.0.5]
  port = [9000]
  txt = ["version=2.58.0"]
"""

WITHDRAWAL_LINE = "=;eth0;IPv4;nas-box;_ethos._tcp;local\n"


def test_parser():
    peers = pds.parse_avahi_browse(SAMPLE_OUTPUT + WITHDRAWAL_LINE)
    # The "=" withdrawal removes the nas-box record; qwen4 remains.
    check("parser: withdrawal drops record", len(peers) == 1 and peers[0]["name"] == "qwen4", f"got {peers}")
    p = peers[0]
    check(
        "parser: fields",
        p["hostname"] == "qwen4.local"
        and p["address"] == "192.168.50.119"
        and p["port"] == 9000
        and p["txt"].get("version") == "2.58.0",
        f"got {p}",
    )

    peers2 = pds.parse_avahi_browse(SAMPLE_OUTPUT)
    check("parser: two records", len(peers2) == 2, f"got {len(peers2)}")
    check("parser: empty output", pds.parse_avahi_browse("") == [])


def test_discover(monkey_subprocess):
    pds.reset_cache()
    original_identity = pds._local_identity
    # Pretend this server IS qwen4 (192.168.50.119) so self-flagging is testable.
    pds._local_identity = lambda: ({"qwen4", "server"}, {"192.168.50.119", "127.0.0.1"})  # type: ignore[assignment]
    try:
        result = pds.discover_peers(force=True)
    finally:
        pds._local_identity = original_identity  # type: ignore[assignment]
    check("discover: available with peers", result["available"] is True and len(result["peers"]) == 2, f"got {result}")
    self_peers = [p for p in result["peers"] if p["self"]]
    check(
        "discover: own server flagged self",
        len(self_peers) == 1 and self_peers[0]["hostname"] == "qwen4",
        f"peers={result['peers']}",
    )
    other = [p for p in result["peers"] if not p["self"]]
    check(
        "discover: url + version",
        bool(other) and other[0]["url"] == "http://192.168.50.215:9000" and other[0]["version"] == "2.59.0",
        f"got {other}",
    )
    check("discover: self sorted first", result["peers"][0]["self"] is True, f"got {result['peers']}")
    # Cache: second call must not re-run avahi-browse.
    calls_before = monkey_subprocess["calls"]
    cached = pds.discover_peers()
    check(
        "discover: cache hit",
        cached.get("cached") is True and monkey_subprocess["calls"] == calls_before,
        f"calls {calls_before} -> {monkey_subprocess['calls']}",
    )
    forced = pds.discover_peers(force=True)
    check(
        "discover: force bypasses cache",
        monkey_subprocess["calls"] == calls_before + 1 and forced.get("cached") is not True,
        "",
    )


def test_no_avahi():
    pds.reset_cache()
    original_which = pds.shutil.which
    pds.shutil.which = lambda name: None  # type: ignore[assignment]
    try:
        result = pds.discover_peers(force=True)
    finally:
        pds.shutil.which = original_which  # type: ignore[assignment]
    check(
        "no avahi-browse → available:false + reason",
        result["available"] is False and bool(result.get("reason")) and result["peers"] == [],
        f"got {result}",
    )


def test_dbus_failure():
    pds.reset_cache()

    def fail_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="Daemon not running")

    original = pds.subprocess.run
    pds.subprocess.run = fail_run  # type: ignore[assignment]
    try:
        result = pds.discover_peers(force=True)
    finally:
        pds.subprocess.run = original  # type: ignore[assignment]
    check(
        "avahi failure → available:false + reason",
        result["available"] is False and "Daemon not running" in (result.get("reason") or ""),
        f"got {result}",
    )


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def test_api():
    from backend.services import users_store

    users_store.save(
        [
            {"id": "1", "username": "admin", "password_hash": "x", "role": "admin", "status": "active"},
            {"id": "2", "username": "alice", "password_hash": "x", "role": "user", "status": "active"},
        ]
    )
    pds.reset_cache()
    r = client.get("/api/network/peers")
    check("peers: no token → 401", r.status_code == 401, f"got {r.status_code}")

    canned = {
        "available": True,
        "reason": None,
        "scanned_at": time.time(),
        "peers": [
            {
                "hostname": "qwen4",
                "address": "192.168.50.119",
                "port": 9000,
                "url": "http://192.168.50.119:9000",
                "version": "2.58.0",
                "self": False,
            },
        ],
    }
    original = pds.discover_peers
    pds.discover_peers = lambda force=False: canned  # type: ignore[assignment]
    try:
        r = client.get("/api/network/peers", headers={"Authorization": f"Bearer {_token('user', 'alice')}"})
        ok = r.status_code == 200 and r.json().get("available") is True and len(r.json().get("peers", [])) == 1
        check("peers: logged-in user → 200 + payload (read-only)", ok, f"got {r.status_code} {r.text[:120]}")
        r2 = client.get("/api/network/peers?refresh=1", headers={"Authorization": f"Bearer {_token('admin', 'admin')}"})
        check("peers: refresh query accepted", r2.status_code == 200, f"got {r2.status_code}")
    finally:
        pds.discover_peers = original  # type: ignore[assignment]


def main() -> int:
    calls = {"calls": 0}

    def fake_run(cmd, *args, **kwargs):
        calls["calls"] += 1
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=SAMPLE_OUTPUT, stderr="")

    original_run = pds.subprocess.run
    original_which = pds.shutil.which
    pds.subprocess.run = fake_run  # type: ignore[assignment]
    pds.shutil.which = lambda name: "/usr/bin/avahi-browse"  # type: ignore[assignment]
    try:
        test_parser()
        test_discover(calls)
        test_no_avahi()
        test_dbus_failure()
        test_api()
    finally:
        pds.subprocess.run = original_run  # type: ignore[assignment]
        pds.shutil.which = original_which  # type: ignore[assignment]
        pds.reset_cache()

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


def socket_gethostname():  # kept for debugging output
    import socket

    return socket.gethostname()


if __name__ == "__main__":
    sys.exit(main())
