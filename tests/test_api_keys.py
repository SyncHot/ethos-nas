#!/usr/bin/env python3
"""API tests for per-user API key CRUD (#189).

Covers: multiple named keys (create/list/revoke), revoked keys → 401 on
/api/* immediately, backward-compatible migration of the legacy single
`api_key` field (EthOS Moments/Photos Android apps keep working), the legacy
`/api/auth/api-key*` alias endpoints, and the no-secrets-in-logs hard rule.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-api-keys-"))

SECRET = "api-keys-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import api_keys_service, users_store  # noqa: E402

ADMIN = "ethostestkeys"
LEGACY_KEY = "ethos_" + "a" * 48
KEY_RE = re.compile(r"^ethos_[a-f0-9]{48}$")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(username: str = ADMIN, role: str = "admin", uid: str = "1") -> str:
    """Mint a JWT carrying the account's *current* token epoch (audit S8)."""
    record = users_store.find_username(username) or {}
    epoch = users_store.token_epoch_of(record)

    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": uid,
                "username": username,
                "role": role,
                "e": epoch,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def main() -> int:
    # Seed an account that still carries the LEGACY single-key field — exactly
    # what an install upgraded from the old model looks like.
    users_store.save(
        [
            {
                "id": "1",
                "username": ADMIN,
                "role": "admin",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "last_login": None,
                "source": "test",
                "api_key": LEGACY_KEY,
            }
        ]
    )
    client = TestClient(app)
    admin_jwt = {"Authorization": f"Bearer {_token()}"}

    print("\n[legacy compatibility]")
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    check("legacy key authenticates through the middleware", response.status_code == 200, str(response.status_code))
    response = client.post("/api/auth/login", json={"api_key": LEGACY_KEY})
    check(
        "legacy key logs in via /api/auth/login",
        response.status_code == 200 and "token" in response.json(),
        str(response.status_code),
    )
    response = client.get("/api/auth/api-key", headers=admin_jwt)
    check(
        "GET /api/auth/api-key alias still works",
        response.status_code == 200 and response.json().get("api_key") == LEGACY_KEY,
        str(response.status_code),
    )

    print("\n[migration]")
    response = client.get("/api/auth/keys", headers=admin_jwt)
    body = response.json() if response.status_code == 200 else {}
    keys = body.get("keys", [])
    check(
        "GET /api/auth/keys lists the migrated legacy key",
        response.status_code == 200 and len(keys) == 1 and keys[0].get("name") == "Default",
        str(response.status_code),
    )
    check(
        "list shows a hint, never the value",
        bool(keys) and keys[0].get("key_hint", "").endswith("aaaa") and LEGACY_KEY not in response.text,
        response.text[:160],
    )
    record = users_store.find_username(ADMIN) or {}
    migrated = (record.get("api_keys") or [{}])[0]
    check(
        "legacy value is preserved as a regular key",
        migrated.get("key") == LEGACY_KEY and "api_key" not in record,
        json.dumps({k: v for k, v in record.items() if k != "api_keys"})[:160],
    )

    print("\n[create]")
    response = client.post("/api/auth/keys", headers=admin_jwt, json={"name": "Phone"})
    created = response.json() if response.status_code == 201 else {}
    phone_key = str(created.get("api_key") or "")
    check(
        "POST /api/auth/keys creates a named key (shown once)",
        response.status_code == 201 and bool(KEY_RE.match(phone_key)) and created.get("name") == "Phone",
        str(response.status_code),
    )
    response = client.get("/api/auth/keys", headers=admin_jwt)
    listed_text = response.text
    check(
        "the new key is listed without its value",
        response.status_code == 200 and len(response.json().get("keys", [])) == 2 and phone_key not in listed_text,
        listed_text[:160],
    )
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {phone_key}"})
    check("the new key authenticates through the middleware", response.status_code == 200, str(response.status_code))
    response = client.post("/api/auth/login", json={"api_key": phone_key})
    check("the new key logs in via /api/auth/login", response.status_code == 200, str(response.status_code))

    print("\n[revoke]")
    phone_id = next(
        (
            k.get("id")
            for k in client.get("/api/auth/keys", headers=admin_jwt).json().get("keys", [])
            if k.get("name") == "Phone"
        ),
        None,
    )
    response = client.post(f"/api/auth/keys/{phone_id}/revoke", headers=admin_jwt)
    check(
        "revoke returns ok",
        response.status_code == 200 and response.json().get("ok") is True,
        str(response.status_code),
    )
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {phone_key}"})
    check("revoked key gets 401 on /api/* immediately", response.status_code == 401, str(response.status_code))
    response = client.post("/api/auth/login", json={"api_key": phone_key})
    check("revoked key cannot log in", response.status_code == 401, str(response.status_code))
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    check("other keys keep working after a revoke", response.status_code == 200, str(response.status_code))
    response = client.post("/api/auth/keys/nope/revoke", headers=admin_jwt)
    check("revoking an unknown key is 404", response.status_code == 404, str(response.status_code))
    response = client.get("/api/auth/keys")
    check("listing without a token is 401", response.status_code == 401, str(response.status_code))

    print("\n[regenerate alias keeps other keys]")
    response = client.post("/api/auth/keys", headers=admin_jwt, json={"name": "Laptop"})
    laptop_key = str(response.json().get("api_key") or "") if response.status_code == 201 else ""
    check("second named key created", bool(KEY_RE.match(laptop_key)), str(response.status_code))
    response = client.post("/api/auth/api-key/regenerate", headers=admin_jwt)
    new_primary = str(response.json().get("api_key") or "") if response.status_code == 200 else ""
    check(
        "regenerate alias returns a fresh primary key",
        response.status_code == 200 and bool(KEY_RE.match(new_primary)) and new_primary != LEGACY_KEY,
        str(response.status_code),
    )
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    check(
        "the old primary key stops working after regeneration", response.status_code == 401, str(response.status_code)
    )
    response = client.get("/api/logs?limit=1", headers={"Authorization": f"Bearer {laptop_key}"})
    check("regeneration does not destroy other named keys", response.status_code == 200, str(response.status_code))
    # The regenerate alias bumps the token epoch (audit S8) — mint a fresh JWT.
    admin_jwt = {"Authorization": f"Bearer {_token()}"}
    response = client.get("/api/auth/api-key", headers=admin_jwt)
    check(
        "GET /api/auth/api-key now returns the fresh primary",
        response.status_code == 200 and response.json().get("api_key") == new_primary,
        str(response.status_code),
    )

    print("\n[limits and hygiene]")
    made = 0
    while made < api_keys_service.MAX_KEYS_PER_USER:
        response = client.post("/api/auth/keys", headers=admin_jwt, json={"name": f"k{made}"})
        if response.status_code != 201:
            break
        made += 1
    response = client.post("/api/auth/keys", headers=admin_jwt, json={"name": "one-too-many"})
    check("active-key limit is enforced (409)", response.status_code == 409, str(response.status_code))
    events = DATA_DIR / "logs" / "events.jsonl"
    leaked = events.exists() and any(
        secret in events.read_text(encoding="utf-8", errors="replace")
        for secret in (phone_key, laptop_key, new_primary)
        if secret
    )
    check("no key value lands in the event log", not leaked)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
