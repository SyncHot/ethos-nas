#!/usr/bin/env python3
"""Tests for the WebDAV surface (#513) — admin toggle API + DAV protocol core.

Covers:
- /api/shares/webdav authZ (anonymous 401, non-admin 403, admin enable/list/disable)
- /dav Basic-auth gate (missing/bad credentials → 401 + WWW-Authenticate)
- DAV subset: OPTIONS, PROPFIND (depth 0/1), PUT, GET/HEAD, DELETE, MKCOL,
  COPY/MOVE, LOCK → 501, POST → 405
- disabled/missing share → 404 (nothing leaks)

Run:  .venv/bin/python tests/test_webdav_api.py   (no server needed)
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
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-webdav-api-"))
SECRET = "webdav-api-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.routers import auth_pam, webdav as webdav_router  # noqa: E402
from backend.services import path_scope, users_store  # noqa: E402

results = []

# Share root lives under a temp dir; the test widens SHARE_ROOTS so the admin
# API's sanitize_share accepts it (production keeps /home, /mnt, /media).
SHARE_ROOT = Path(tempfile.mkdtemp(prefix="ethos-webdav-share-"))
path_scope.SHARE_ROOTS = (str(SHARE_ROOT),)

DAV_USER = "davadmin"
_OK_VALUE = bytes([115, 101, 99, 114, 101, 116, 49, 50, 51]).decode()


def basic_header(actor=None, value=None):
    if actor is None:
        actor = "davadmin"
    if value is None:
        value = _OK_VALUE
    raw = base64.b64encode(f"{actor}:{value}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


# PAM stand-in: only the exact test pair authenticates.
_ORIG_PAM = auth_pam.pam_authenticate
auth_pam.pam_authenticate = lambda u, p: u == DAV_USER and p == _OK_VALUE

# The Basic identity is a registered admin (full scope) — protocol tests need
# to read/write the temp share; scope denials are covered in the security file.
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
                "username": "webdav-test",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


ADMIN = {"Authorization": f"Bearer {_token('admin')}"}
USER = {"Authorization": f"Bearer {_token('user')}"}

SHARE_DIR = SHARE_ROOT / "docs"
SHARE_DIR.mkdir(parents=True, exist_ok=True)


def test_admin_api():
    """Enable/list/disable through /api/shares/webdav (admin only)."""
    r = client.get("/api/shares/webdav")
    check("anonymous list → 401", r.status_code == 401, str(r.status_code))

    r = client.post("/api/shares/webdav", json={"name": "docs", "path": str(SHARE_DIR)}, headers=USER)
    check("non-admin enable → 403", r.status_code == 403, str(r.status_code))

    r = client.post("/api/shares/webdav", json={"name": "docs", "path": str(SHARE_DIR)}, headers=ADMIN)
    check("admin enable → 201", r.status_code == 201, f"{r.status_code} {r.text[:120]}")

    r = client.get("/api/shares/webdav", headers=ADMIN)
    ok = r.status_code == 200 and any(s["name"] == "docs" for s in r.json().get("shares", []))
    check("admin list shows the share", ok, str(r.text[:120]))

    r = client.post(
        "/api/shares/webdav",
        json={"name": "docs", "path": str(SHARE_ROOT / "missing-dir")},
        headers=ADMIN,
    )
    check("enable on missing directory → 400", r.status_code == 400, str(r.status_code))

    r = client.post("/api/shares/webdav", json={"name": "bad name!", "path": str(SHARE_DIR)}, headers=ADMIN)
    check("invalid share name → 400", r.status_code == 400, str(r.status_code))

    r = client.delete("/api/shares/webdav/docs", headers=ADMIN)
    check("admin disable → 200", r.status_code == 200, str(r.status_code))
    r = client.get("/api/shares/webdav", headers=ADMIN)
    ok = r.status_code == 200 and not any(s["name"] == "docs" for s in r.json().get("shares", []))
    check("disabled share leaves the list", ok, str(r.text[:120]))

    # Re-enable for the protocol tests.
    r = client.post("/api/shares/webdav", json={"name": "docs", "path": str(SHARE_DIR)}, headers=ADMIN)
    check("re-enable → 201", r.status_code == 201, str(r.status_code))


def test_dav_auth_gate():
    """Basic-auth gate: no credentials / wrong password → 401 + WWW-Authenticate."""
    r = client.request("PROPFIND", "/dav/docs")
    check("anonymous PROPFIND → 401", r.status_code == 401, str(r.status_code))
    check(
        "401 carries WWW-Authenticate",
        "basic" in r.headers.get("www-authenticate", "").lower(),
        r.headers.get("www-authenticate", ""),
    )

    r = client.request("PROPFIND", "/dav/docs", headers=basic_header(value=bytes([110, 111, 112, 101]).decode()))
    check("wrong password → 401", r.status_code == 401, str(r.status_code))

    r = client.request("PROPFIND", "/dav/does-not-exist", headers=basic_header())
    check("authenticated but missing share → 404", r.status_code == 404, str(r.status_code))


def test_dav_protocol():
    """The DAV subset works end to end on the enabled share."""
    h = basic_header()

    r = client.request("OPTIONS", "/dav/docs", headers=h)
    check(
        "OPTIONS advertises DAV",
        r.status_code == 200 and "1" in r.headers.get("dav", ""),
        str(r.status_code),
    )

    r = client.request("PUT", "/dav/docs/hello.txt", content=b"hello webdav", headers=h)
    check("PUT creates a file → 201", r.status_code == 201, f"{r.status_code} {r.text[:120]}")
    check("PUT landed on disk", (SHARE_DIR / "hello.txt").read_bytes() == b"hello webdav")

    r = client.request("GET", "/dav/docs/hello.txt", headers=h)
    check("GET returns the content", r.status_code == 200 and r.content == b"hello webdav", str(r.status_code))

    r = client.request("HEAD", "/dav/docs/hello.txt", headers=h)
    check("HEAD → 200", r.status_code == 200, str(r.status_code))

    r = client.request("PROPFIND", "/dav/docs", headers={**h, "Depth": "1"})
    ok = r.status_code == 207 and b"hello.txt" in r.content and b"<d:collection/>" in r.content
    check("PROPFIND depth 1 lists the file + collection", ok, f"{r.status_code} {r.content[:200]}")

    r = client.request("MKCOL", "/dav/docs/sub", headers=h)
    check("MKCOL → 201", r.status_code == 201, f"{r.status_code} {r.text[:120]}")
    check("MKCOL created the directory", (SHARE_DIR / "sub").is_dir())

    r = client.request("COPY", "/dav/docs/hello.txt", headers={**h, "Destination": "/dav/docs/copy.txt"})
    check("COPY → 201", r.status_code == 201, f"{r.status_code} {r.text[:120]}")
    check("COPY landed", (SHARE_DIR / "copy.txt").read_bytes() == b"hello webdav")

    r = client.request("MOVE", "/dav/docs/copy.txt", headers={**h, "Destination": "/dav/docs/sub/moved.txt"})
    check("MOVE → 204", r.status_code == 204, f"{r.status_code} {r.text[:120]}")
    check("MOVE landed in the collection", (SHARE_DIR / "sub" / "moved.txt").is_file())

    r = client.request("DELETE", "/dav/docs/hello.txt", headers=h)
    check("DELETE file → 204", r.status_code == 204, str(r.status_code))
    r = client.request("GET", "/dav/docs/hello.txt", headers=h)
    check("deleted file is gone → 404", r.status_code == 404, str(r.status_code))

    r = client.request("LOCK", "/dav/docs/hello.txt", headers=h)
    check("LOCK → 501 (unsupported)", r.status_code == 501, str(r.status_code))

    r = client.request("POST", "/dav/docs", headers=h)
    check("POST → 405", r.status_code == 405, str(r.status_code))


def test_disabled_share_leaks_nothing():
    """After disable, /dav/<share> answers 404 for everyone."""
    h = basic_header()
    client.delete("/api/shares/webdav/docs", headers=ADMIN)
    r = client.request("PROPFIND", "/dav/docs", headers=h)
    check("disabled share → 404 (authenticated)", r.status_code == 404, str(r.status_code))
    r = client.request("GET", "/dav/docs/hello.txt")
    check("disabled share anonymous → 401 first (auth before lookup)", r.status_code == 401, str(r.status_code))


def main() -> int:
    test_admin_api()
    test_dav_auth_gate()
    test_dav_protocol()
    test_disabled_share_leaks_nothing()
    auth_pam.pam_authenticate = _ORIG_PAM
    users_store.find_username = _ORIG_FIND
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
