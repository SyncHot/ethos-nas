#!/usr/bin/env python3
"""Power schedule / Wake-on-LAN API (#180) — guard test.

Boots its own instance with a temporary DATA_DIR (like test_audit_api.py):
  - /api/power/* requires a JWT and an admin account (401 / 403),
  - entries CRUD persists through the versioned json_store and survives a
    simulated restart (a fresh Store over the same file),
  - "send now" builds the correct magic packet (socket patched — no real
    network traffic) and reports the outcome through the notification center,
  - validation errors are non-2xx with a `detail`, unknown ids are 404.

Run: .venv/bin/python tests/test_power_schedule_api.py
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "power-api-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-power-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import json_store, power_schedule_service as svc, users_store  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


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


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "admin")
USER = _auth("user", "power-viewer")

MAC = "AA:BB:CC:DD:EE:FF"
NORMALIZED_MAC = "aa:bb:cc:dd:ee:ff"


class _FakeSocket:
    """Captures sendto() calls instead of touching the network."""

    instances: list["_FakeSocket"] = []

    def __init__(self, family, sock_type):
        self.sent = []
        self.closed = False
        _FakeSocket.instances.append(self)

    def setsockopt(self, *args):
        pass

    def settimeout(self, seconds):
        pass

    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))

    def close(self):
        self.closed = True


def _expected_packet(mac: str) -> bytes:
    mac_bytes = bytes.fromhex(mac.replace(":", ""))
    return b"\xff" * 6 + mac_bytes * 16


class _FakeSocketModule:
    """Drop-in for the ``socket`` module binding inside the service only.

    Patching the real module would break TestClient/anyio (they need real
    socketpair), so the service's own name is swapped instead.
    """

    import socket as _real_socket

    AF_INET = _real_socket.AF_INET
    SOCK_DGRAM = _real_socket.SOCK_DGRAM
    SOL_SOCKET = _real_socket.SOL_SOCKET
    SO_BROADCAST = _real_socket.SO_BROADCAST
    socket = _FakeSocket


def main():
    users_store.save(
        [
            {"id": "1", "username": "admin", "password_hash": "x", "role": "admin", "status": "active"},
            {"id": "2", "username": "power-viewer", "password_hash": "x", "role": "user", "status": "active"},
        ]
    )

    # ── AuthZ: JWT + admin only ─────────────────────────────────────────────
    r = client.get("/api/power/entries")
    check("no token → 401", r.status_code == 401, f"got {r.status_code}")

    for method, path, body in [
        ("GET", "/api/power/entries", None),
        ("POST", "/api/power/entries", {"name": "x", "mac": MAC}),
        ("PATCH", "/api/power/entries/nope", {"name": "x", "mac": MAC}),
        ("DELETE", "/api/power/entries/nope", None),
        ("POST", "/api/power/entries/nope/send", None),
    ]:
        r = client.request(method, path, json=body, headers=USER)
        check(f"non-admin {method} {path} → 403", r.status_code == 403, f"got {r.status_code}")

    # ── Empty listing for admin ─────────────────────────────────────────────
    r = client.get("/api/power/entries", headers=ADMIN)
    body = r.json() if r.status_code == 200 else {}
    check(
        "admin GET → 200 with items envelope",
        r.status_code == 200 and body.get("items") == [] and body.get("total") == 0,
        f"got {r.status_code} {body}",
    )

    # ── Validation: bad MAC / bad schedule / missing name ───────────────────
    r = client.post("/api/power/entries", json={"name": "bad", "mac": "not-a-mac"}, headers=ADMIN)
    check(
        "invalid MAC → 400 with detail",
        r.status_code == 400 and isinstance(r.json().get("detail"), str),
        f"got {r.status_code} {r.text}",
    )

    r = client.post("/api/power/entries", json={"name": "", "mac": MAC}, headers=ADMIN)
    check("empty name → 422 (body validation)", r.status_code == 422, f"got {r.status_code}")

    # ── Create + list ───────────────────────────────────────────────────────
    r = client.post(
        "/api/power/entries",
        json={
            "name": "Living room PC",
            "mac": MAC,
            "ip": "192.168.50.77",
            "schedule": "07:30",
            "weekly_plan": [{"day": 0, "time": "07:30"}],
            "exceptions": ["2027-01-01"],
        },
        headers=ADMIN,
    )
    created = r.json() if r.status_code == 201 else {}
    check(
        "admin POST → 201 with normalized entry",
        r.status_code == 201 and created.get("mac") == NORMALIZED_MAC and created.get("id"),
        f"got {r.status_code} {created}",
    )
    entry_id = created.get("id", "")

    # Verify weekly_plan and exceptions persisted on create
    check(
        "weekly_plan persisted on create",
        created.get("weekly_plan") == [{"day": 0, "time": "07:30"}],
        f"got {created.get('weekly_plan')}",
    )
    check(
        "exceptions persisted on create",
        created.get("exceptions") == ["2027-01-01"],
        f"got {created.get('exceptions')}",
    )

    r = client.get("/api/power/entries", headers=ADMIN)
    items = r.json().get("items", [])
    check(
        "GET lists the new entry",
        r.status_code == 200 and any(e.get("id") == entry_id for e in items),
        f"got {r.json()}",
    )

    # ── Update ──────────────────────────────────────────────────────────────
    r = client.patch(
        f"/api/power/entries/{entry_id}",
        json={"name": "Study PC", "mac": MAC, "ip": "", "schedule": "25:00"},
        headers=ADMIN,
    )
    check("invalid schedule → 400", r.status_code == 400, f"got {r.status_code} {r.text}")

    r = client.patch(
        f"/api/power/entries/{entry_id}",
        json={"name": "Study PC", "mac": MAC, "ip": "192.168.50.77", "schedule": "08:15", "enabled": False},
        headers=ADMIN,
    )
    updated = r.json() if r.status_code == 200 else {}
    check(
        "PATCH updates name/schedule/enabled",
        r.status_code == 200
        and updated.get("name") == "Study PC"
        and updated.get("schedule") == "08:15"
        and updated.get("enabled") is False,
        f"got {r.status_code} {updated}",
    )

    # ── weekly_plan / exceptions PATCH merge ────────────────────────────────
    r = client.patch(
        f"/api/power/entries/{entry_id}",
        json={
            "name": "Study PC",
            "mac": MAC,
            "ip": "192.168.50.77",
            "schedule": "08:15",
            "enabled": False,
            "weekly_plan": [{"day": 1, "time": "06:45"}],
            "exceptions": ["2027-01-01"],
        },
        headers=ADMIN,
    )
    updated_wp = r.json() if r.status_code == 200 else {}
    check(
        "PATCH updates weekly_plan and preserves exceptions",
        r.status_code == 200
        and updated_wp.get("weekly_plan") == [{"day": 1, "time": "06:45"}]
        and updated_wp.get("exceptions") == ["2027-01-01"],
        f"got {r.status_code} {updated_wp}",
    )

    # Invalid weekly_plan → 400
    r = client.patch(
        f"/api/power/entries/{entry_id}",
        json={"name": "Study PC", "mac": MAC, "weekly_plan": [{"day": 7, "time": "25:00"}]},
        headers=ADMIN,
    )
    check("invalid weekly_plan → 400", r.status_code == 400, f"got {r.status_code} {r.text}")

    # Invalid exceptions → 400
    r = client.patch(
        f"/api/power/entries/{entry_id}",
        json={"name": "Study PC", "mac": MAC, "exceptions": ["2027-13-01"]},
        headers=ADMIN,
    )
    check("invalid exceptions date → 400", r.status_code == 400, f"got {r.status_code} {r.text}")

    # ── Send now: magic packet bytes + notification (socket patched) ────────
    _FakeSocket.instances.clear()
    with mock.patch.object(svc, "socket", _FakeSocketModule):
        r = client.post(f"/api/power/entries/{entry_id}/send", headers=ADMIN)
    send_body = r.json() if r.status_code == 200 else {}
    check(
        "send → 200 with ok flag (probe semantics)",
        r.status_code == 200 and send_body.get("ok") is True,
        f"got {r.status_code} {send_body}",
    )

    packets = [pkt for sock in _FakeSocket.instances for pkt, addr in sock.sent]
    check(
        "magic packet bytes are correct (FF×6 + MAC×16)",
        any(pkt == _expected_packet(NORMALIZED_MAC) for pkt in packets),
        f"packets={[pkt.hex() for pkt in packets][:2]}",
    )
    addrs = {addr for sock in _FakeSocket.instances for _, addr in sock.sent}
    check(
        "sent to broadcast + entry IP",
        ("255.255.255.255", 9) in addrs and ("192.168.50.77", 9) in addrs,
        f"addrs={addrs}",
    )

    r = client.get("/api/power/entries", headers=ADMIN)
    stored = next((e for e in r.json().get("items", []) if e.get("id") == entry_id), {})
    check(
        "send stamps last_sent_at/last_result on the entry",
        bool(stored.get("last_sent_at")) and "Magic packet sent" in str(stored.get("last_result")),
        f"got {stored}",
    )

    notif_file = Path(_tmp) / "notifications.json"
    notified = notif_file.exists() and "Wake-on-LAN" in notif_file.read_text(encoding="utf-8")
    check("outcome reported through the notification center", notified, "no Wake-on-LAN event in notifications.json")

    # ── Persistence across a simulated restart (fresh Store over the file) ──
    fresh = json_store.Store(svc.DATA_FILE, svc._default_store, version=svc.SCHEMA_VERSION, migrate=svc._migrate)
    data = fresh.load()
    check(
        "entries persist across restarts (versioned store on disk)",
        any(e.get("id") == entry_id and e.get("name") == "Study PC" for e in data.get("entries", [])),
        f"got {data}",
    )

    # ── Cap: creation beyond MAX_ENTRIES is refused ─────────────────────────
    original_cap = svc.MAX_ENTRIES
    try:
        svc.MAX_ENTRIES = 1
        r = client.post("/api/power/entries", json={"name": "one too many", "mac": MAC}, headers=ADMIN)
        check(
            "entry cap reached → 400",
            r.status_code == 400 and "cap" in str(r.json().get("detail", "")).lower(),
            f"got {r.status_code} {r.text}",
        )
    finally:
        svc.MAX_ENTRIES = original_cap

    # ── Unknown ids → 404 ───────────────────────────────────────────────────
    r = client.patch("/api/power/entries/does-not-exist", json={"name": "x", "mac": MAC}, headers=ADMIN)
    check("PATCH unknown id → 404", r.status_code == 404, f"got {r.status_code}")

    r = client.post("/api/power/entries/does-not-exist/send", headers=ADMIN)
    check("send unknown id → 404", r.status_code == 404, f"got {r.status_code}")

    # ── Delete ──────────────────────────────────────────────────────────────
    r = client.delete(f"/api/power/entries/{entry_id}", headers=ADMIN)
    check("DELETE → ok", r.status_code == 200 and r.json().get("ok") is True, f"got {r.status_code} {r.text}")

    r = client.delete(f"/api/power/entries/{entry_id}", headers=ADMIN)
    check("DELETE again → 404", r.status_code == 404, f"got {r.status_code}")

    r = client.get("/api/power/entries", headers=ADMIN)
    check("listing is empty after delete", r.json().get("total") == 0, f"got {r.json()}")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    sys.exit(code)
