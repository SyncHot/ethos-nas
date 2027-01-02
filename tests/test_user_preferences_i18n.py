#!/usr/bin/env python3
"""User preferences i18n endpoint (#1149).

Tests GET/POST /api/system/user-preferences per-user store with validation.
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "user-prefs-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-user-prefs-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402  # pyright: ignore[reportMissingImports]
from backend.main import app  # noqa: E402
from backend.services import users_store  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(username: str, role: str = "user") -> str:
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


def _auth(username: str, role: str = "user") -> dict:
    return {"Authorization": f"Bearer {_token(username, role)}"}


def main():
    # Create test user
    users_store.save(
        [
            {"id": "1", "username": "alice", "password_hash": "x", "role": "user", "status": "active"},
            {"id": "2", "username": "bob", "password_hash": "x", "role": "admin", "status": "active"},
        ]
    )

    # Auth required
    r = client.get("/api/system/user-preferences")
    check("GET without token → 401", r.status_code == 401, f"got {r.status_code}")

    # GET default locale
    r = client.get("/api/system/user-preferences", headers=_auth("alice"))
    body = r.json() if r.status_code == 200 else {}
    check("GET returns 200", r.status_code == 200, f"got {r.status_code}")
    check("GET returns locale key", "locale" in body, f"body={body}")
    check("GET default locale is en", body.get("locale") == "en", f"locale={body.get('locale')}")
    locales = body.get("locales") or []
    codes = [item.get("code") for item in locales if isinstance(item, dict)]
    check("GET lists available locales from index.json", codes == ["en", "pl"], f"codes={codes}")
    check("index.json is not treated as a locale", "index" not in codes, f"codes={codes}")
    check(
        "locales carry label + dir",
        all(isinstance(i.get("label"), str) and i.get("dir") in ("ltr", "rtl") for i in locales)
        if locales else False,
        f"locales={locales}",
    )

    # POST valid locale
    r = client.post("/api/system/user-preferences", headers=_auth("alice"), json={"locale": "pl"})
    check("POST valid locale → 200", r.status_code == 200, f"got {r.status_code}")
    body = r.json() if r.status_code == 200 else {}
    check("POST returns locale pl", body.get("locale") == "pl", f"body={body}")

    # GET persists
    r = client.get("/api/system/user-preferences", headers=_auth("alice"))
    body = r.json()
    check("GET after POST returns pl", body.get("locale") == "pl", f"locale={body.get('locale')}")

    # PUT alias works
    r = client.put("/api/system/user-preferences", headers=_auth("alice"), json={"locale": "en"})
    check("PUT valid locale → 200", r.status_code == 200, f"got {r.status_code}")

    # GET after PUT
    r = client.get("/api/system/user-preferences", headers=_auth("alice"))
    body = r.json()
    check("GET after PUT returns en", body.get("locale") == "en", f"locale={body.get('locale')}")

    # Validation rejects unknown locale
    r = client.post("/api/system/user-preferences", headers=_auth("alice"), json={"locale": "xx"})
    check("POST invalid locale → 400", r.status_code == 400, f"got {r.status_code}")
    check("POST index is rejected (not a locale)", client.post("/api/system/user-preferences", headers=_auth("alice"), json={"locale": "index"}).status_code == 400, "index accepted as locale")

    # Per-user isolation
    r = client.get("/api/system/user-preferences", headers=_auth("bob"))
    body = r.json()
    check("Bob default locale is en", body.get("locale") == "en", f"locale={body.get('locale')}")

    # Persisted file exists
    prefs_path = Path(_tmp) / "user-preferences" / "alice.json"
    check("Prefs file created", prefs_path.exists(), f"path={prefs_path}")
    if prefs_path.exists():
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
        check("File contains locale en", data.get("locale") == "en", f"data={data}")

    # Summary
    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    if passed != total:
        sys.exit(1)


if __name__ == "__main__":
    main()
