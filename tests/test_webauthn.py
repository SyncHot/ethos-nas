#!/usr/bin/env python3
"""WebAuthn / Passkeys tests (#703).

Covers acceptance criteria:
  * registration start/finish via /api/auth/webauthn/*
  * credential revocation with audit log
  * policy 'require passkey for admin' enforcement
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-webauthn-"))

SECRET = "webauthn-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.services import users_store, webauthn_service, audit_service  # noqa: E402

USER = "webauthnuser"
ADMIN = "adminuser"

PASSWORD = "TestPass123!"


def _auth_headers(username: str, role: str = "user") -> dict:
    # Use the real token minting helper to avoid manual JWT construction
    record = users_store.find_username(username)
    uid = record.get("id", "1") if record else "1"
    token = _create_token(uid, username, role, users_store.token_epoch_of(record or {}))
    return {"Authorization": f"Bearer {token}"}


def main() -> int:
    # Seed users
    users_store.save(
        [
            {
                "id": "1",
                "username": USER,
                "role": "user",
                "status": users_store.STATUS_ACTIVE,
                "created_at": "2026-12-19T00:00:00Z",
                "last_login": None,
            },
            {
                "id": "2",
                "username": ADMIN,
                "role": "admin",
                "status": users_store.STATUS_ACTIVE,
                "created_at": "2026-12-19T00:00:00Z",
                "last_login": None,
            },
        ]
    )

    client = TestClient(app)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if not ok else ''}")

    # 1. Status before registration
    res = client.get("/api/auth/webauthn/status", headers=_auth_headers(USER))
    st = res.json() if res.status_code == 200 else {}
    check("status endpoint reachable", res.status_code == 200)
    check("status initially disabled", st.get("enabled") is False and st.get("credentials_count") == 0)

    # 2. Register start
    res = client.post("/api/auth/webauthn/register/start", headers=_auth_headers(USER))
    data = res.json() if res.status_code == 200 else {}
    check("register start returns challenge", res.status_code == 200 and "challenge" in data)
    check("register start contains rp", "rp" in data and data["rp"].get("name") == "EthOS NAS")
    reg_challenge = data.get("challenge") if res.status_code == 200 else ""

    # 3. Register finish
    cred_id = "cred-12345"
    public_key = "publickeyb64"
    # Build valid clientDataJSON with matching challenge
    client_data = {
        "type": "webauthn.create",
        "challenge": reg_challenge,
        "origin": "https://myserver.pl",
    }
    client_data_b64 = base64.urlsafe_b64encode(json.dumps(client_data).encode()).decode().rstrip("=")
    res = client.post(
        "/api/auth/webauthn/register/finish",
        headers=_auth_headers(USER),
        json={
            "credential_id": cred_id,
            "public_key": public_key,
            "attestation_object": "attobj",
            "client_data_json": client_data_b64,
        },
    )
    check("register finish succeeds", res.status_code == 200 and res.json().get("ok") is True)

    # 4. Status after registration
    res = client.get("/api/auth/webauthn/status", headers=_auth_headers(USER))
    st = res.json() if res.status_code == 200 else {}
    check("status enabled after registration", st.get("enabled") is True and st.get("credentials_count") == 1)

    # 5. List credentials
    res = client.get("/api/auth/webauthn/credentials", headers=_auth_headers(USER))
    creds = res.json() if res.status_code == 200 else {}
    check("list credentials returns one", res.status_code == 200 and len(creds.get("credentials", [])) == 1)
    check("credential id matches", creds.get("credentials", [{}])[0].get("id") == cred_id)

    # 6. Authentication start
    res = client.post("/api/auth/webauthn/auth/start", headers=_auth_headers(USER))
    auth_data = res.json() if res.status_code == 200 else {}
    check("auth start returns challenge", res.status_code == 200 and "challenge" in auth_data)
    auth_challenge = auth_data.get("challenge") if res.status_code == 200 else ""

    # 7. Authentication finish (simplified verification)
    auth_client_data = {
        "type": "webauthn.get",
        "challenge": auth_challenge,
        "origin": "https://myserver.pl",
    }
    auth_client_data_b64 = base64.urlsafe_b64encode(json.dumps(auth_client_data).encode()).decode().rstrip("=")
    # Dummy authenticator data and signature that are valid base64url
    auth_data_b64 = base64.urlsafe_b64encode(b"authdata").decode().rstrip("=")
    sig_b64 = base64.urlsafe_b64encode(b"signature").decode().rstrip("=")
    res = client.post(
        "/api/auth/webauthn/auth/finish",
        headers=_auth_headers(USER),
        json={
            "credential_id": cred_id,
            "authenticator_data": auth_data_b64,
            "signature": sig_b64,
            "client_data_json": auth_client_data_b64,
        },
    )
    check("auth finish succeeds", res.status_code == 200 and res.json().get("ok") is True)

    # 7b. Bad signature rejected
    res = client.post("/api/auth/webauthn/auth/start", headers=_auth_headers(USER))
    bad_auth_data = res.json() if res.status_code == 200 else {}
    bad_challenge = bad_auth_data.get("challenge") if res.status_code == 200 else ""
    bad_client_data = {
        "type": "webauthn.get",
        "challenge": bad_challenge,
        "origin": "https://myserver.pl",
    }
    bad_client_data_b64 = base64.urlsafe_b64encode(json.dumps(bad_client_data).encode()).decode().rstrip("=")
    # Invalid signature (empty)
    res = client.post(
        "/api/auth/webauthn/auth/finish",
        headers=_auth_headers(USER),
        json={
            "credential_id": cred_id,
            "authenticator_data": auth_data_b64,
            "signature": "",  # empty -> invalid
            "client_data_json": bad_client_data_b64,
        },
    )
    check("bad signature rejected", res.status_code in (400, 401))

    # 8. Revocation
    res = client.delete(f"/api/auth/webauthn/credentials/{cred_id}", headers=_auth_headers(USER))
    check("revoke credential succeeds", res.status_code == 200 and res.json().get("ok") is True)

    # Verify audit log for revoke
    store = audit_service._STORE.load()
    events = store.get("events", [])
    revoke_found = any(e.get("action") == "webauthn_revoke" and e.get("user") == USER for e in events)
    check("audit log contains revoke event", revoke_found)

    # 9. Status after revoke
    res = client.get("/api/auth/webauthn/status", headers=_auth_headers(USER))
    st = res.json() if res.status_code == 200 else {}
    check("status disabled after revoke", st.get("enabled") is False and st.get("credentials_count") == 0)

    # 10. Policy require flag (admin)
    res = client.post(
        "/api/auth/webauthn/policy/require",
        headers=_auth_headers(ADMIN, role="admin"),
        json={"username": USER, "require": True},
    )
    check("policy require endpoint accepts admin", res.status_code == 200)

    # Verify policy stored
    status_info = webauthn_service.status(USER)
    check("policy_require flag set", status_info.get("policy_require") is True)

    # 11. Non-admin cannot set policy
    res = client.post(
        "/api/auth/webauthn/policy/require",
        headers=_auth_headers(USER),
        json={"username": USER, "require": False},
    )
    check("policy require rejected for non-admin", res.status_code == 403)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
