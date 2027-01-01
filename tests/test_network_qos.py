#!/usr/bin/env python3
"""Tests for Network QoS API and service."""

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # type: ignore

# Setup test environment
os.environ.setdefault("ETHOS_TEST_PASSWORD", "test")
os.environ.setdefault("ETHOS_DATA_DIR", str(Path("/tmp/ethos-test-data")))

from backend.main import app  # noqa: E402

client = TestClient(app)

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main():
    # GET /api/network/qos requires auth; unauthenticated should be 401
    r = client.get("/api/network/qos")
    check("GET /api/network/qos without token is 401", r.status_code == 401)

    # PUT without admin should be forbidden (401/403)
    r2 = client.put("/api/network/qos/eth0", json={"rate_mbit": 100})
    check("PUT /api/network/qos without admin is forbidden", r2.status_code in (401, 403))

    # Test service directly
    from backend.services import network_qos_service as qos

    # Reset store
    qos._store().save({})
    # Set limit
    try:
        # Mock helper call to avoid real tc
        orig_call = qos._call_helper

        def mock_call(req):
            if req["action"] == "qos_set":
                return {"ok": True, "interface": req["interface"], "limit": {"rate_mbit": req["rate"]}}
            if req["action"] == "qos_list":
                return {"ok": True, "interface": req["interface"], "limit": {"rate_mbit": 100}}
            return {"ok": True}

        qos._call_helper = mock_call
        res = qos.set_limit("eth0", 100)
        check("set_limit returns ok", res.get("ok") and res.get("rate_mbit") == 100)
        limits = qos.load_limits()
        check("limit persisted in store", limits.get("eth0") == 100)
        # Delete limit
        qos.delete_limit("eth0")
        limits2 = qos.load_limits()
        check("limit removed from store", "eth0" not in limits2)
    except Exception as exc:
        check("service set/delete works", False, str(exc))
    finally:
        qos._call_helper = orig_call

    # Validation: rate out of range
    try:
        qos.set_limit("eth1", 0)
        check("set_limit rejects rate 0", False)
    except qos.QoSValidationError:
        check("set_limit rejects rate 0", True)
    except Exception:
        check("set_limit rejects rate 0", False, "wrong exception")

    # Test reapply_all
    qos._store().save({"eth1": 50})
    orig_call2 = qos._call_helper
    calls = []

    def mock_call2(req):
        calls.append(req)
        return {"ok": True}

    qos._call_helper = mock_call2
    qos.reapply_all()
    check(
        "reapply_all called helper for stored limits", any(c["interface"] == "eth1" and c["rate"] == 50 for c in calls)
    )
    qos._call_helper = orig_call2

    failed = [i for i in results if not i[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
