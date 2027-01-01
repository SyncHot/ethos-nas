#!/usr/bin/env python3
"""Regression test for logout cookie path bug (#1128).

Ensures that POST /api/auth/logout clears the ethos_token cookie with
Path=/ and Max-Age=0, so the browser stops sending it. After logout a
protected endpoint accessed with only the cookie must return 401.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-auth-logout-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "auth-logout-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.main import app  # noqa: E402

PASSWORD = "LogoutPass123"
USER = "logouttest"

auth_module.pam_authenticate = lambda username, password: password == PASSWORD and username == USER

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


client = TestClient(app)

print("login sets the named session cookie")
r = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("login succeeds", r.status_code == 200 and r.json().get("token"), str(r.status_code))
cookie = client.cookies.get("ethos_token")
check("ethos_token cookie is set", bool(cookie), str(cookie))

print("cookie-based auth works")
r2 = client.get("/api/health/status")
check("protected endpoint works with cookie only", r2.status_code == 200, str(r2.status_code))

print("logout clears the cookie with correct Path and Max-Age")
r3 = client.post("/api/auth/logout")
check("logout returns ok", r3.status_code == 200 and r3.json().get("ok"), str(r3.status_code))
set_cookie = r3.headers.get("set-cookie", "")
check("Set-Cookie header present", bool(set_cookie), set_cookie)
check("Set-Cookie contains Path=/", "Path=/" in set_cookie, set_cookie)
# ensure the typo Path=/); is not present
check("Set-Cookie does NOT contain Path=/);", "Path=/);" not in set_cookie, set_cookie)
check("Set-Cookie contains Max-Age=0", "Max-Age=0" in set_cookie, set_cookie)

# TestClient updates its cookie jar from Set-Cookie
cookie_after = client.cookies.get("ethos_token")
check("client cookie jar cleared after logout", cookie_after is None, str(cookie_after))

print("subsequent request with only cookie returns 401")
r4 = client.get("/api/health/status")
check("protected endpoint returns 401 after logout", r4.status_code == 401, str(r4.status_code))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
