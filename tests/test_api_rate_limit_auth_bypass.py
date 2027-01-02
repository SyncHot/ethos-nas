#!/usr/bin/env python3
"""Regression test for rate limiter bypass via bogus Authorization header.

Issue #1145: rate limiter must not be bypassed by mere presence of an
Authorization / cookie / query token header. Only a fully verified JWT
should skip rate limiting.

The test uses an in-process FastAPI TestClient with a temporary data dir.
It patches _verify_token so we can simulate a valid token without needing
a real user / signing.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-rate-limit-test-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "rate-limit-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
import backend.main as main_module
from backend.main import app, _API_RATE_ATTEMPTS

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def client_for(ip):
    return TestClient(app, client=(ip, 5555))


def reset_rate():
    _API_RATE_ATTEMPTS.clear()


print("Rate limiter must NOT be bypassed by bogus Authorization header")
# Lower limit for fast test
orig_limit = main_module.API_RATE_LIMIT_PER_MINUTE
main_module.API_RATE_LIMIT_PER_MINUTE = 3
reset_rate()

c = client_for("10.0.0.1")
path = "/api/system/status"
codes = []
for i in range(5):
    resp = c.get(path, headers={"Authorization": "x"})
    codes.append(resp.status_code)

# First three requests should reach auth middleware and return 401
# Fourth should be throttled to 429
ok_bogus = codes[0] == 401 and codes[1] == 401 and codes[2] == 401 and codes[3] == 429
check("bogus Authorization does NOT bypass rate limit", ok_bogus, f"codes={codes}")
if not ok_bogus:
    print("  Expected 401,401,401,429,...")
    sys.exit(1)

print("Rate limiter must be bypassed by a valid JWT")
reset_rate()
from unittest.mock import patch


def fake_verify(token):
    # Accept only the specific test token
    return {"username": "testuser", "role": "user", "sub": "1", "e": 0} if token == "valid-token" else None


with patch("backend.routers.auth._verify_token", side_effect=fake_verify):
    c2 = client_for("10.0.0.2")
    codes_valid = []
    for i in range(5):
        resp = c2.get(path, headers={"Authorization": "Bearer valid-token"})
        codes_valid.append(resp.status_code)

    # With a verified token the middleware should skip rate limiting entirely,
    # so we never see 429. The endpoint will succeed (200) because the token
    # is considered valid by the patched verifier.
    ok_valid = all(code == 200 for code in codes_valid)
    check("valid JWT bypasses rate limit (no 429)", ok_valid, f"codes={codes_valid}")

main_module.API_RATE_LIMIT_PER_MINUTE = orig_limit

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
