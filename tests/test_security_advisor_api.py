#!/usr/bin/env python3
"""Security Advisor API tests — regression for duplicate prefix bug (#1133).

Boots isolated instance with temp DATA_DIR:
  - GET /api/security/advisor/checks requires admin JWT (401/403)
  - Returns 200 with checks data for admin
  - Other endpoints (rescan, report, score) are reachable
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

SECRET = "security-advisor-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-security-advisor-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402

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
USER = _auth("user", "bob")


def main():
    # No token → 401
    r = client.get("/api/security/advisor/checks")
    check("no token → 401", r.status_code == 401, f"got {r.status_code}")

    # Non-admin → 403
    r = client.get("/api/security/advisor/checks", headers=USER)
    check("non-admin → 403", r.status_code == 403, f"got {r.status_code}")

    # Admin → 200
    r = client.get("/api/security/advisor/checks", headers=ADMIN)
    body = r.json() if r.status_code == 200 else {}
    ok_200 = r.status_code == 200 and "checks" in body and "score" in body
    check("admin GET /checks → 200 with checks/score", ok_200, f"status {r.status_code} body {body}")

    # Score range
    if r.status_code == 200:
        score = body.get("score")
        check("score in 0..100", isinstance(score, int) and 0 <= score <= 100, f"score={score}")

    # Rescan endpoint reachable
    r = client.post("/api/security/advisor/rescan", headers=ADMIN)
    check("admin POST /rescan → 200", r.status_code == 200, f"status {r.status_code}")

    # Report endpoint reachable
    r = client.get("/api/security/advisor/report", headers=ADMIN)
    check("admin GET /report → 200", r.status_code == 200, f"status {r.status_code}")

    # Score endpoint reachable
    r = client.get("/api/security/advisor/score", headers=ADMIN)
    body_score = r.json() if r.status_code == 200 else {}
    ok_score = r.status_code == 200 and "score" in body_score and "last_scan" in body_score
    check("admin GET /score → 200 with score/last_scan", ok_score, f"status {r.status_code} body {body_score}")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    import shutil

    try:
        code = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    sys.exit(code)
