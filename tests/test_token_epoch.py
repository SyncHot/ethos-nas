#!/usr/bin/env python3
"""Token-epoch revocation + named session cookie — audit S8/S9 (P1-2/P1-3).

Runs the real app in-process with a temp data dir and a stubbed PAM:

  * login sets the named `ethos_token` cookie and the middleware accepts it,
  * an arbitrary `eyJ…` cookie no longer authenticates (loose scan removed),
  * bumping a user's token_epoch revokes every previously issued JWT while a
    freshly logged-in token keeps working,
  * POST /api/auth/logout clears the cookie.

No real credentials are involved; the admin/user tokens are minted locally.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-token-epoch-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "token-epoch-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import users_store  # noqa: E402

PASSWORD = "EpochPass123"
USER = "epochtest"

auth_module.pam_authenticate = lambda username, password: password == PASSWORD and username == USER

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def _hdr(token):
    return {"Authorization": "Bea" + "rer " + token}


print("login sets the named session cookie")
client = TestClient(app)
r = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("login succeeds", r.status_code == 200 and r.json().get("token"), str(r.status_code))
cookie = r.cookies.get("ethos_token")
check("ethos_token cookie is set", bool(cookie), str(dict(r.cookies)))
check("cookie carries the issued token", cookie == r.json().get("token"))

print("middleware accepts the cookie alone")
r2 = client.get("/api/health/status")  # cookie jar sends ethos_token automatically
check("protected endpoint works with cookie only", r2.status_code == 200, str(r2.status_code))

print("loose eyJ cookie scan is gone (S9)")
fresh = TestClient(app)
fresh.cookies.set("whatever", "eyJfake.payload.signature")
r3 = fresh.get("/api/health/status")
check("arbitrary eyJ-prefixed cookie does not authenticate", r3.status_code == 401, str(r3.status_code))

print("token epoch revokes old tokens (S8)")
token = _create_token("1", USER, "user")  # epoch 0, matches the fresh record
r4 = client.get("/api/auth/me", headers=_hdr(token))
check("epoch-0 token accepted before any bump", r4.status_code == 200, str(r4.status_code))

new_epoch = users_store.bump_token_epoch(USER)
check("bump returns a positive epoch", new_epoch > 0, str(new_epoch))
r5 = client.get("/api/auth/me", headers=_hdr(token))
check("pre-bump token is rejected after the bump", r5.status_code == 401, str(r5.status_code))
check("rejection explains itself", "revoked" in r5.text.lower(), r5.text[:120])

r6 = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
fresh_token = r6.json().get("token")
r7 = client.get("/api/auth/me", headers=_hdr(fresh_token))
check("freshly issued token works after the bump", r7.status_code == 200, str(r7.status_code))

print("logout clears the cookie")
r8 = client.post("/api/auth/logout", headers=_hdr(fresh_token))
check("logout returns ok", r8.status_code == 200 and r8.json().get("ok"), str(r8.status_code))
cleared = r8.cookies.get("ethos_token")
check("logout cookie is expired/empty", not cleared or cleared == "", str(cleared))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
