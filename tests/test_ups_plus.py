#!/usr/bin/env python3
"""UPS+ parity tests (#716).

Verifies:
  - simulated upsc controls UI status (probe returns expected fields)
  - self-test schedule executes and logs
  - shutdown policy dry-run respects thresholds
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "ups-plus-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-ups-plus-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config
config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient
from backend.main import app
from backend.services import ups_service, ups_self_test_service, shutdown_policy_service

client = TestClient(app, raise_server_exceptions=False)
results = []

def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))

def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(json.dumps({"sub": username, "username": username, "role": role, "exp": int(time.time())+3600, "iat": int(time.time())}).encode())
    sig = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"

def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}

ADMIN = _auth("admin", "admin")

_UPSC_OK = """#!/bin/sh
if [ "$1" = "-l" ]; then
    echo "fakesups"
    exit 0
fi
cat <<'EOF'
device.mfr: APC
ups.status: OB DISCHRG
battery.charge: 45.2
ups.load: 30
battery.runtime: 1200
ups.test.result: OK
ups.test.date: 2026-12-01
EOF
"""

def _write_upsc(body: str) -> str:
    p = Path(_tmp) / "upsc"
    p.write_text(body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)

def main():
    # 1. Simulated upsc controls UI status
    config.settings.UPS_UPSC_BIN = _write_upsc(_UPSC_OK)
    ups_service.reset_cache()
    r = client.get("/api/system/ups", headers=ADMIN)
    body = r.json()
    check("UPS probe available", r.status_code == 200 and body.get("available") is True, f"{r.status_code}")
    check("UPS device reported", body.get("device") == "fakesups", f"{body.get('device')}")
    check("Battery percent parsed", body.get("battery_percent") == 45.2, f"{body.get('battery_percent')}")
    check("Runtime parsed", body.get("runtime_seconds") == 1200.0, f"{body.get('runtime_seconds')}")
    check("Test result parsed", body.get("test_result") == "OK", f"{body.get('test_result')}")

    # 2. Self-test schedule executes and logs
    sched = ups_self_test_service.update_schedule({"enabled": True, "interval_days": 1})
    check("Self-test schedule enabled", sched["enabled"] is True, f"{sched}")
    # Force run
    ups_self_test_service._STORE.update(lambda s: {**s, "last_run": None})
    import asyncio
    asyncio.run(ups_self_test_service._tick())
    sched2 = ups_self_test_service.get_schedule()
    check("Self-test schedule logged", sched2.get("last_run") is not None, f"{sched2.get('last_run')}")

    # 3. Shutdown policy dry-run respects thresholds
    policy = shutdown_policy_service.update_policy({
        "enabled": True,
        "dry_run": True,
        "battery_threshold_percent": 50,
        "load_threshold_percent": None,
        "delay_seconds": 0,
        "action": "shutdown",
    })
    check("Shutdown policy enabled", policy["policy"]["enabled"] is True)

    # Evaluate with synthetic UPS state below threshold and discharging
    ups_state = {"available": True, "synthetic": True, "status": "OB DISCHRG", "battery_percent": 40, "load_percent": 20}
    eval_res = shutdown_policy_service.evaluate(policy["policy"], ups_state)
    check("Shutdown policy triggered by battery", eval_res["triggered"] is True, f"{eval_res['reasons']}")

    # Clean up
    config.settings.UPS_UPSC_BIN = ""
    ups_service.reset_cache()
    shutil.rmtree(_tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1

if __name__ == "__main__":
    sys.exit(main())