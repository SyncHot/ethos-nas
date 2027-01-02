#!/usr/bin/env python3
"""Regression test for health report admin gating.

Issue #1135: /api/health/report/* must be admin-only.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-health-report-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "health-report-test-secret",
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


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def test_user_forbidden():
    print("\n[User must get 403 on all health/report endpoints]")
    failures = 0
    user_hdr = hdrs("regular-user")
    # list
    r = client.get("/api/health/report", headers=user_hdr)
    if not check("GET /api/health/report → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    # generate
    r = client.post("/api/health/report/generate", headers=user_hdr)
    if not check("POST /api/health/report/generate → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    # get report (dummy id)
    r = client.get("/api/health/report/does-not-exist", headers=user_hdr)
    if not check("GET /api/health/report/{id} → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    # download html
    r = client.get("/api/health/report/does-not-exist/html", headers=user_hdr)
    if not check("GET /api/health/report/{id}/html → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    # download csv
    r = client.get("/api/health/report/does-not-exist/csv", headers=user_hdr)
    if not check("GET /api/health/report/{id}/csv → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    # download pdf
    r = client.get("/api/health/report/does-not-exist/pdf", headers=user_hdr)
    if not check("GET /api/health/report/{id}/pdf → 403 for user", r.status_code == 403, f"HTTP {r.status_code}"):
        failures += 1
    return failures


def test_admin_allowed():
    print("\n[Admin must be allowed]")
    failures = 0
    admin_hdr = hdrs("admin-user", role="admin")
    # list
    r = client.get("/api/health/report", headers=admin_hdr)
    if not check("GET /api/health/report → 200 for admin", r.status_code == 200, f"HTTP {r.status_code}"):
        failures += 1
    # generate
    r = client.post("/api/health/report/generate", headers=admin_hdr)
    if not check("POST /api/health/report/generate → 200 for admin", r.status_code == 200, f"HTTP {r.status_code}"):
        failures += 1
    else:
        # ensure not 403
        if r.status_code == 403:
            print(f"  [FAIL] Admin generate got 403")
            failures += 1
    return failures


if __name__ == "__main__":
    f1 = test_user_forbidden()
    f2 = test_admin_allowed()
    total = f1 + f2
    if total == 0:
        print("\nAll checks passed")
        sys.exit(0)
    else:
        print(f"\n{total} check(s) failed")
        sys.exit(1)
