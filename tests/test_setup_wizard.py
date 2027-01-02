"""Regression tests for setup wizard step validation (issue #1152).

Behavioral coverage:
  * non-admin token → 403
  * unknown step → 400
  * payload too large → 413
  * unknown keys → 400
  * valid admin request → 200 and persisted
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-test-wizard-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(TMP),
        "ETHOS_JWT_SECRET": "wizard-test-secret",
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


def test_non_admin_forbidden():
    r = client.post(
        "/api/setup/wizard-step",
        json={"step": "language", "payload": {"lang": "en"}},
        headers=hdrs("bob", "user"),
    )
    assert r.status_code == 403, f"expected 403 for non-admin, got {r.status_code}"


def test_admin_valid_step_persists():
    r = client.post(
        "/api/setup/wizard-step",
        json={"step": "language", "payload": {"lang": "en"}},
        headers=hdrs("admin", "admin"),
    )
    assert r.status_code == 200, f"expected 200 for admin, got {r.status_code}"
    from backend.services import json_store

    store = json_store.get(TMP / "setup-wizard.json", dict)
    data = store.load()
    assert data.get("language") == {"lang": "en"}, f"payload not persisted: {data}"


def test_unknown_step_400():
    r = client.post(
        "/api/setup/wizard-step",
        json={"step": "unknown", "payload": {}},
        headers=hdrs("admin", "admin"),
    )
    assert r.status_code == 400, f"expected 400 for unknown step, got {r.status_code}"


def test_payload_too_large_413():
    big = {"a": "x" * 2000}
    r = client.post(
        "/api/setup/wizard-step",
        json={"step": "language", "payload": big},
        headers=hdrs("admin", "admin"),
    )
    assert r.status_code == 413, f"expected 413 for oversized payload, got {r.status_code}"


def test_unknown_keys_400():
    r = client.post(
        "/api/setup/wizard-step",
        json={"step": "language", "payload": {"lang": "en", "extra": "no"}},
        headers=hdrs("admin", "admin"),
    )
    assert r.status_code == 400, f"expected 400 for unknown keys, got {r.status_code}"
