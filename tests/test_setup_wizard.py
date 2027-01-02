#!/usr/bin/env python3
"""Regression test for setup wizard step validation (issue #1152).

Checks:
  * non-admin token → 403
  * unknown step → 400
  * payload too large → 413
  * unknown keys → 400
  * valid admin request → 200 and persisted
"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-test-wizard-"))
os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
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


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


failures = 0

print("\n[Admin gate]")
r = client.post(
    "/api/setup/wizard-step", json={"step": "language", "payload": {"lang": "en"}}, headers=hdrs("bob", "user")
)
if not check("non-admin → 403", r.status_code == 403, f"HTTP {r.status_code}"):
    failures += 1

print("\n[Valid admin]")
r = client.post(
    "/api/setup/wizard-step", json={"step": "language", "payload": {"lang": "en"}}, headers=hdrs("admin", "admin")
)
if not check("admin valid → 200", r.status_code == 200, f"HTTP {r.status_code}"):
    failures += 1
else:
    # verify persisted
    from backend.services import json_store

    store = json_store.get(DATA / "setup-wizard.json", dict)
    data = store.load()
    if not check("payload persisted", data.get("language") == {"lang": "en"}, str(data)):
        failures += 1

print("\n[Unknown step]")
r = client.post("/api/setup/wizard-step", json={"step": "unknown", "payload": {}}, headers=hdrs("admin", "admin"))
if not check("unknown step → 400", r.status_code == 400, f"HTTP {r.status_code}"):
    failures += 1

print("\n[Payload too large]")
big = {"a": "x" * 2000}
r = client.post("/api/setup/wizard-step", json={"step": "language", "payload": big}, headers=hdrs("admin", "admin"))
if not check("oversized payload → 413", r.status_code == 413, f"HTTP {r.status_code}"):
    failures += 1

print("\n[Unknown keys]")
r = client.post(
    "/api/setup/wizard-step",
    json={"step": "language", "payload": {"lang": "en", "extra": "no"}},
    headers=hdrs("admin", "admin"),
)
if not check("unknown key → 400", r.status_code == 400, f"HTTP {r.status_code}"):
    failures += 1

print("\n[Summary]")
if failures == 0:
    print("All checks passed")
    sys.exit(0)
else:
    print(f"{failures} check(s) failed")
    sys.exit(1)
