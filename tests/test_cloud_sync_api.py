#!/usr/bin/env python3
"""End-to-end test — Cloud Sync API admin gating (#1129).

Runs the real app in-process with a temp data dir. Tokens are minted with the
test JWT secret, so no PAM account is needed. The router must reject every
endpoint for non-admin users with 403 and allow admins through.

Self-cleaning: throwaway DATA_DIR removed at the end.
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-cloud-sync-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "cloud-sync-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.routers.auth import _create_token
from backend.main import app

client = TestClient(app)


def hdrs(username: str, role: str = "user") -> dict:
    token = _create_token("1", username, role)
    return {"Authorization": "Bearer " + token}


ADMIN_HDRS = hdrs("cloud-admin", role="admin")
USER_HDRS = hdrs("cloud-user", role="user")

ADMIN_GATED = [
    ("GET", "/api/cloud-sync/schedules", None),
    ("POST", "/api/cloud-sync/schedules", {"name": "t", "source": "/mnt/a", "remote": "r", "remote_path": "p"}),
    ("PATCH", "/api/cloud-sync/schedules/dummy-id", {"name": "x"}),
    ("DELETE", "/api/cloud-sync/schedules/dummy-id", None),
    ("POST", "/api/cloud-sync/schedules/dummy-id/run", None),
    ("GET", "/api/cloud-sync/history", None),
    ("GET", "/api/cloud-sync/remotes", None),
    ("POST", "/api/cloud-sync/remotes/test?remote=testremote", None),
]


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def test_auth_required():
    print("\n[A — auth required]")
    failures = 0
    for method, url in [("GET", "/api/cloud-sync/schedules"), ("GET", "/api/cloud-sync/history")]:
        r = client.request(method, url)
        if not check(f"{method} {url} without JWT → 401", r.status_code == 401, f"HTTP {r.status_code}"):
            failures += 1
    return failures


def test_admin_gate():
    print("\n[B — non-admin blocked from admin-gated routes]")
    failures = 0
    for method, url, body in ADMIN_GATED:
        r = client.request(method, url, json=body, headers=USER_HDRS)
        label = f"{method} {url.split('?')[0]}"
        if not check(f"{label} → 403 for non-admin", r.status_code == 403, f"HTTP {r.status_code}"):
            failures += 1
    return failures


def test_admin_passes():
    print("\n[C — admin passes the gate]")
    failures = 0
    r = client.get("/api/cloud-sync/schedules", headers=ADMIN_HDRS)
    if not check("GET /schedules → 200 for admin", r.status_code == 200, f"HTTP {r.status_code}"):
        failures += 1
    else:
        body = r.json()
        if not check("response contains schedules list", isinstance(body.get("schedules"), list), ""):
            failures += 1
    r = client.get("/api/cloud-sync/history", headers=ADMIN_HDRS)
    if not check("GET /history → 200 for admin", r.status_code == 200, f"HTTP {r.status_code}"):
        failures += 1
    r = client.get("/api/cloud-sync/remotes", headers=ADMIN_HDRS)
    if not check("GET /remotes → 200 for admin", r.status_code == 200, f"HTTP {r.status_code}"):
        failures += 1
    return failures


def main():
    failures = 0
    try:
        failures += test_auth_required()
        failures += test_admin_gate()
        failures += test_admin_passes()
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    print(f"\n{'PASS' if failures == 0 else 'FAIL'} — {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
