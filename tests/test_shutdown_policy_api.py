#!/usr/bin/env python3
"""Low-power auto-shutdown policy API (#181) — guard test.

Boots its own instance with a temporary DATA_DIR (like test_ups_api.py):
  - /api/system/shutdown-policy GET/PUT and /test require a JWT + admin (401/403),
  - the default policy is safe: enabled=false, dry_run=true,
  - invalid payloads are rejected with 400 (bad action, out-of-range thresholds),
  - a valid PUT persists to the json_store file under DATA_DIR (survives restarts),
  - evaluate() semantics: thresholds trigger only while discharging,
  - the test/dry-run endpoint demonstrates the decision path on synthetic UPS
    state and NEVER executes a power-off (subprocess.run is instrumented and
    must record zero calls).

Run: .venv/bin/python tests/test_shutdown_policy_api.py
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "shutdown-policy-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-shutdown-policy-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import shutdown_policy_service, ups_service  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


def _token(role: str, username: str) -> str:
    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": username,
                "username": username,
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth(role: str, username: str) -> dict:
    return {"Authorization": f"Bearer {_token(role, username)}"}


ADMIN = _auth("admin", "admin")
USER = _auth("user", "policy-viewer")

POLICY_FILE = Path(_tmp) / "shutdown_policy.json"


def main() -> int:
    original_upsc = config.settings.UPS_UPSC_BIN
    # No UPS in this test environment: the probe must answer available=false.
    config.settings.UPS_UPSC_BIN = str(Path(_tmp) / "definitely-not-upsc")
    ups_service.reset_cache()

    # Instrument subprocess.run so any power-off attempt is recorded, never run.
    _subprocess_calls: list = []
    _original_run = subprocess.run

    def _recording_run(*args, **kwargs):
        _subprocess_calls.append(args)
        raise AssertionError("subprocess.run must never be called by the policy endpoints")

    try:
        # ── Auth: 401 without a token, 403 for non-admins ───────────────────
        r = client.get("/api/system/shutdown-policy")
        check("GET no token → 401", r.status_code == 401, f"got {r.status_code}")

        r = client.put("/api/system/shutdown-policy", headers=USER, json={"enabled": True})
        check("PUT non-admin → 403", r.status_code == 403, f"got {r.status_code}")

        r = client.post("/api/system/shutdown-policy/test", headers=USER, json={})
        check("test non-admin → 403", r.status_code == 403, f"got {r.status_code}")

        # ── Default policy is safe ───────────────────────────────────────────
        r = client.get("/api/system/shutdown-policy", headers=ADMIN)
        body = r.json() if r.status_code == 200 else {}
        policy = body.get("policy") or {}
        check(
            "admin GET → 200 with safe defaults",
            r.status_code == 200
            and policy.get("enabled") is False
            and policy.get("dry_run") is True
            and policy.get("battery_threshold_percent") == 20
            and policy.get("load_threshold_percent") is None
            and policy.get("delay_seconds") == 300
            and policy.get("action") == "shutdown",
            f"got {r.status_code} {policy}",
        )

        # ── Validation: bad payloads → 400 ───────────────────────────────────
        for payload, label in [
            ({"action": "halt"}, "unknown action"),
            ({"battery_threshold_percent": 150}, "battery threshold > 100"),
            ({"load_threshold_percent": -5}, "negative load threshold"),
            ({"delay_seconds": 99999}, "delay out of range"),
        ]:
            r = client.put("/api/system/shutdown-policy", headers=ADMIN, json=payload)
            check(f"PUT {label} → 400", r.status_code == 400, f"got {r.status_code}")

        # ── Valid PUT persists (json_store file under DATA_DIR) ──────────────
        valid = {
            "enabled": True,
            "dry_run": True,
            "battery_threshold_percent": 15,
            "load_threshold_percent": 80,
            "delay_seconds": 60,
            "action": "shutdown",
        }
        r = client.put("/api/system/shutdown-policy", headers=ADMIN, json=valid)
        check("admin PUT valid → 200", r.status_code == 200, f"got {r.status_code} {r.text}")
        r = client.get("/api/system/shutdown-policy", headers=ADMIN)
        policy = (r.json() or {}).get("policy") or {}
        check(
            "GET reflects the stored policy",
            policy.get("enabled") is True
            and policy.get("battery_threshold_percent") == 15
            and policy.get("load_threshold_percent") == 80
            and policy.get("delay_seconds") == 60,
            f"got {policy}",
        )
        check(
            "policy persisted to shutdown_policy.json",
            POLICY_FILE.exists()
            and json.loads(POLICY_FILE.read_text(encoding="utf-8")).get("policy", {}).get("battery_threshold_percent")
            == 15,
            f"file={POLICY_FILE} exists={POLICY_FILE.exists()}",
        )

        # ── evaluate() semantics (pure function) ─────────────────────────────
        pol = shutdown_policy_service.get_policy()["policy"]
        ev = shutdown_policy_service.evaluate(
            pol, {"available": True, "status": "OB LB", "battery_percent": 10, "load_percent": 30}
        )
        check(
            "discharging + low battery → triggered/shutdown",
            ev["triggered"] is True and ev["action"] == "shutdown",
            f"got {ev}",
        )

        ev = shutdown_policy_service.evaluate(
            pol, {"available": True, "status": "OL CHRG", "battery_percent": 5, "load_percent": 90}
        )
        check("charging at low battery → NOT triggered", ev["triggered"] is False, f"got {ev}")

        ev = shutdown_policy_service.evaluate(
            pol, {"available": True, "status": "OB", "battery_percent": 50, "load_percent": 85}
        )
        check("discharging + high load ≥ threshold → triggered", ev["triggered"] is True, f"got {ev}")

        ev = shutdown_policy_service.evaluate(pol, {"available": False, "reason": "nut-not-installed"})
        check(
            "UPS unavailable → not triggered, clean reason",
            ev["triggered"] is False and ev["ups_available"] is False,
            f"got {ev}",
        )

        # ── Test/dry-run endpoint: decision path WITHOUT executing ───────────
        subprocess.run = _recording_run  # type: ignore[assignment]
        try:
            r = client.post(
                "/api/system/shutdown-policy/test",
                headers=ADMIN,
                json={"status": "OB LB", "battery_percent": 10, "load_percent": 30},
            )
            body = r.json() if r.status_code == 200 else {}
            ev = body.get("evaluation") or {}
            check(
                "test run (synthetic breach) → 200, triggered, executed=false",
                r.status_code == 200
                and body.get("executed") is False
                and body.get("dry_run") is True
                and ev.get("triggered") is True
                and ev.get("action") == "shutdown"
                and ev.get("synthetic") is True,
                f"got {r.status_code} {body}",
            )

            r = client.post(
                "/api/system/shutdown-policy/test",
                headers=ADMIN,
                json={"status": "OL CHRG", "battery_percent": 90, "load_percent": 10},
            )
            body = r.json() if r.status_code == 200 else {}
            ev = body.get("evaluation") or {}
            check(
                "test run (on line power) → not triggered",
                r.status_code == 200 and ev.get("triggered") is False and body.get("executed") is False,
                f"got {r.status_code} {body}",
            )

            # No synthetic state + no UPS installed → clean unavailable evaluation.
            r = client.post("/api/system/shutdown-policy/test", headers=ADMIN, json={})
            body = r.json() if r.status_code == 200 else {}
            ev = body.get("evaluation") or {}
            check(
                "test run (no UPS) → unavailable, not triggered",
                r.status_code == 200 and ev.get("triggered") is False and ev.get("ups_available") is False,
                f"got {r.status_code} {body}",
            )
        finally:
            subprocess.run = _original_run  # type: ignore[assignment]

        check("no subprocess executed by any endpoint", len(_subprocess_calls) == 0, f"calls={_subprocess_calls}")

    finally:
        config.settings.UPS_UPSC_BIN = original_upsc
        ups_service.reset_cache()
        shutil.rmtree(_tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        pass
    sys.exit(code)
