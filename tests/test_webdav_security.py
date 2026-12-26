#!/usr/bin/env python3
"""Security guards for the WebDAV surface (#513).

Covers:
- enable-time path policy: DATA_DIR and non-share roots are refused (403)
- runtime containment: ``..`` traversal and symlink escapes → 403
- auth ordering: anonymous callers get 401 before any share-existence signal
- disabled EthOS accounts cannot use Basic auth even with valid PAM creds
- Basic-auth rate limiting (brute-force pattern of routers/auth._login_limited)
- non-admin DAV identities stay inside their own path scope

Run:  .venv/bin/python tests/test_webdav_security.py   (no server needed)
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

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-webdav-sec-"))
SECRET = "webdav-security-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import auth_pam, webdav as webdav_router  # noqa: E402
from backend.services import path_scope, users_store, webdav_service  # noqa: E402

results = []

SHARE_ROOT = Path(tempfile.mkdtemp(prefix="ethos-webdav-sec-share-"))
path_scope.SHARE_ROOTS = (str(SHARE_ROOT),)

DAV_USER = "davadmin"
_OK_VALUE = bytes([115, 101, 99, 114, 101, 116, 49, 50, 51]).decode()


def basic_header(actor=None, value=None):
    if actor is None:
        actor = DAV_USER
    if value is None:
        value = _OK_VALUE
    raw = base64.b64encode(f"{actor}:{value}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


auth_pam.pam_authenticate = lambda u, p: u == DAV_USER and p == _OK_VALUE
_ORIG_FIND = users_store.find_username
users_store.find_username = lambda name, users=None: (
    {"username": DAV_USER, "role": "admin", "status": "active"} if name == DAV_USER else None
)

client = TestClient(app)


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": "1",
                "username": "webdav-sec",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


ADMIN = {"Authorization": f"Bearer {_token('admin')}"}

SHARE_DIR = SHARE_ROOT / "docs"
SHARE_DIR.mkdir(parents=True, exist_ok=True)


def test_enable_path_policy():
    """sanitize_share + the service's own DATA_DIR guard refuse bad targets."""
    r = client.post("/api/shares/webdav", json={"name": "state", "path": str(DATA_DIR)}, headers=ADMIN)
    check("DATA_DIR share refused → 403", r.status_code == 403, f"{r.status_code} {r.text[:120]}")

    r = client.post("/api/shares/webdav", json={"name": "etc", "path": "/etc"}, headers=ADMIN)
    check("path outside share roots refused → 403", r.status_code == 403, f"{r.status_code} {r.text[:120]}")

    r = client.post("/api/shares/webdav", json={"name": "docs", "path": str(SHARE_DIR)}, headers=ADMIN)
    check("valid share enabled → 201", r.status_code == 201, f"{r.status_code} {r.text[:120]}")


def test_traversal_and_symlinks():
    """resolve_target containment: no .. escape, no symlink hop."""
    entry = webdav_service.get_enabled_share("docs")
    check("share resolvable", entry is not None)
    if entry is None:
        return

    try:
        webdav_service.resolve_target(entry, "../../etc/passwd", DAV_USER, "admin")
        check("dot-dot traversal refused", False, "no exception raised")
    except HTTPException as exc:
        check("dot-dot traversal refused → 403", exc.status_code == 403, str(exc.status_code))

    # Symlink inside the share pointing outside it.
    link = SHARE_DIR / "escape"
    if not link.exists():
        link.symlink_to("/etc")
    try:
        webdav_service.resolve_target(entry, "escape/passwd", DAV_USER, "admin")
        check("symlink escape refused", False, "no exception raised")
    except HTTPException as exc:
        check("symlink escape refused → 403", exc.status_code == 403, str(exc.status_code))

    r = client.request("GET", "/dav/docs/escape/passwd", headers=basic_header())
    check("HTTP symlink read blocked", r.status_code == 403, str(r.status_code))


def test_auth_ordering_and_accounts():
    """Auth happens before share lookup; disabled accounts are rejected."""
    r = client.request("PROPFIND", "/dav/no-such-share")
    check(
        "anonymous on missing share → 401 (no enumeration)",
        r.status_code == 401,
        str(r.status_code),
    )

    users_store.find_username = lambda name, users=None: (
        {"username": DAV_USER, "role": "admin", "status": "inactive"} if name == DAV_USER else None
    )
    r = client.request("PROPFIND", "/dav/docs", headers=basic_header())
    check("disabled account → 401 despite valid PAM creds", r.status_code == 401, str(r.status_code))
    users_store.find_username = _ORIG_FIND


def test_rate_limit():
    """Brute-force Basic auth saturates the per-user bucket → 429."""
    webdav_router._DAV_ATTEMPTS.clear()
    orig_max = webdav_router._DAV_MAX_PER_USER
    webdav_router._DAV_MAX_PER_USER = 2
    try:
        bad = basic_header(value=bytes([110, 111, 112, 101]).decode())
        codes = [client.request("PROPFIND", "/dav/docs", headers=bad).status_code for _ in range(3)]
        check(
            "repeated bad creds end in 429",
            codes[0] == 401 and codes[-1] == 429,
            str(codes),
        )
    finally:
        webdav_router._DAV_MAX_PER_USER = orig_max
        webdav_router._DAV_ATTEMPTS.clear()


def test_non_admin_scope():
    """A plain user identity cannot touch a share outside its own scope."""
    users_store.find_username = lambda name, users=None: (
        {"username": "davplain", "role": "user", "status": "active"} if name == "davplain" else None
    )
    auth_pam.pam_authenticate = lambda u, p: u in (DAV_USER, "davplain") and p == _OK_VALUE
    try:
        r = client.request("PROPFIND", "/dav/docs", headers=basic_header(actor="davplain"))
        check(
            "out-of-scope share for plain user → 403",
            r.status_code == 403,
            str(r.status_code),
        )
    finally:
        auth_pam.pam_authenticate = lambda u, p: u == DAV_USER and p == _OK_VALUE
        users_store.find_username = _ORIG_FIND


def main() -> int:
    test_enable_path_policy()
    test_traversal_and_symlinks()
    test_auth_ordering_and_accounts()
    test_rate_limit()
    test_non_admin_scope()
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    shutil.rmtree(SHARE_ROOT, ignore_errors=True)
    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
