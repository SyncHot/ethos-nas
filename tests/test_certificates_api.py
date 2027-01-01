#!/usr/bin/env python3
"""Regression test for certificates API duplicate prefix bug (#1132).

GET /api/certificates must return 200 with admin JWT.
Before fix the router was mounted with prefix /api/certificates and
the routes themselves also started with /api/certificates, resulting in
404 for /api/certificates and 200 for /api/certificates/api/certificates.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-certs-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "cert-test-secret",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.routers.auth import _create_token
from backend.main import app

client = TestClient(app)


def admin_headers():
    token = _create_token("1", "admin", "admin")
    return {"Authorization": f"Bearer {token}"}


def test_get_certificates_returns_200_for_admin():
    r = client.get("/api/certificates", headers=admin_headers())
    assert r.status_code == 200, f"Expected 200, got {r.status_code} {r.text}"
    data = r.json()
    assert isinstance(data, list), "Expected list response"


def test_get_certificates_403_for_non_admin():
    token = _create_token("2", "bob", "user")
    headers = {"Authorization": f"Bearer {token}"}
    r = client.get("/api/certificates", headers=headers)
    assert r.status_code == 403, f"Expected 403 for non-admin, got {r.status_code}"


def test_duplicate_prefix_is_404():
    # The old duplicated path should now be 404
    r = client.get("/api/certificates/api/certificates", headers=admin_headers())
    assert r.status_code == 404, f"Duplicate prefix should be 404, got {r.status_code}"


def test_get_certificate_by_id():
    # create a cert via service so endpoint returns something
    from backend.services import cert_manager_service

    entry = cert_manager_service.request_acme("example.com", "core-ui")
    r = client.get(f"/api/certificates/{entry['id']}", headers=admin_headers())
    assert r.status_code == 200, f"GET by id failed: {r.status_code} {r.text}"
    data = r.json()
    assert data["id"] == entry["id"]


if __name__ == "__main__":
    print("Running certificate API regression tests...")
    test_get_certificates_returns_200_for_admin()
    print("PASS: GET /api/certificates 200 for admin")
    test_get_certificates_403_for_non_admin()
    print("PASS: GET /api/certificates 403 for non-admin")
    test_duplicate_prefix_is_404()
    print("PASS: duplicate prefix returns 404")
    test_get_certificate_by_id()
    print("PASS: GET /api/certificates/{id} works")
    print("All tests passed.")
