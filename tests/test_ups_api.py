#!/usr/bin/env python3
"""UPS / NUT read-only status API (#179) — guard test.

Boots its own instance with a temporary DATA_DIR (like test_power_schedule_api.py):
  - /api/system/ups requires a JWT and an admin account (401 / 403),
  - a missing NUT answers a clean {"available": false} — never a 500,
  - a fake `upsc` on disk (ETHOS_UPSC_BIN-style override via settings) reports
    device status: battery %, load, runtime and a human status label,
  - an empty `upsc -l` / non-zero exit maps to the no-device empty state.

The probe is cached for 30 s, so every scenario calls ups_service.reset_cache().

Run: .venv/bin/python tests/test_ups_api.py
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

SECRET = "ups-api-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-ups-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import ups_service  # noqa: E402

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
USER = _auth("user", "ups-viewer")

_UPSC_OK = """#!/bin/sh
# Fake NUT client: one device, on line and charging.
if [ "$1" = "-l" ]; then
    echo "fakesups"
    exit 0
fi
cat <<'EOF'
device.mfr: American Power Conversion
device.model: Back-UPS CS 650
ups.status: OL CHRG
battery.charge: 87.5
ups.load: 23
battery.runtime: 1800
battery.voltage: 226.4
EOF
"""

_UPSC_EMPTY = """#!/bin/sh
# Fake NUT client: installed but no device configured.
if [ "$1" = "-l" ]; then
    exit 0
fi
echo "ERROR: No configuration section mentioned for \"ups\"" >&2
exit 1
"""

_UPSC_FAIL = """#!/bin/sh
# Fake NUT client: binary present, server unreachable (non-zero exit).
exit 2
"""


def _write_upsc(name: str, body: str) -> str:
    path = Path(_tmp) / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def main() -> int:
    original_bin = config.settings.UPS_UPSC_BIN
    try:
        # ── Auth ─────────────────────────────────────────────────────────────
        r = client.get("/api/system/ups")
        check("no token → 401", r.status_code == 401, f"got {r.status_code}")

        r = client.get("/api/system/ups", headers=USER)
        check("non-admin → 403", r.status_code == 403, f"got {r.status_code}")

        # ── NUT absent: clean empty state, never a 500 ───────────────────────
        config.settings.UPS_UPSC_BIN = str(Path(_tmp) / "definitely-not-upsc")
        ups_service.reset_cache()
        r = client.get("/api/system/ups", headers=ADMIN)
        body = r.json() if r.status_code == 200 else {}
        check(
            "NUT missing → 200 available=false",
            r.status_code == 200 and body.get("available") is False,
            f"got {r.status_code} {r.text}",
        )
        check(
            "NUT missing → reason nut-not-installed",
            body.get("reason") == "nut-not-installed",
            f"got {body.get('reason')}",
        )

        # ── Fake upsc present: device status parsed ──────────────────────────
        config.settings.UPS_UPSC_BIN = _write_upsc("upsc-ok", _UPSC_OK)
        ups_service.reset_cache()
        r = client.get("/api/system/ups", headers=ADMIN)
        body = r.json()
        check(
            "upsc present → available=true",
            r.status_code == 200 and body.get("available") is True,
            f"got {r.status_code} {r.text}",
        )
        check("device reported", body.get("device") == "fakesups", f"got {body.get('device')}")
        check("battery percent parsed", body.get("battery_percent") == 87.5, f"got {body.get('battery_percent')}")
        check("load parsed", body.get("load_percent") == 23.0, f"got {body.get('load_percent')}")
        check("runtime parsed", body.get("runtime_seconds") == 1800.0, f"got {body.get('runtime_seconds')}")
        check(
            "status label humanised (OL CHRG → Charging)",
            body.get("status_label") == "Charging" and body.get("status") == "OL CHRG",
            f"got {body.get('status')!r} / {body.get('status_label')!r}",
        )

        # ── Fake upsc with no device configured → no-device ──────────────────
        config.settings.UPS_UPSC_BIN = _write_upsc("upsc-empty", _UPSC_EMPTY)
        ups_service.reset_cache()
        r = client.get("/api/system/ups", headers=ADMIN)
        body = r.json()
        check(
            "no device → available=false reason=no-device",
            r.status_code == 200 and body.get("available") is False and body.get("reason") == "no-device",
            f"got {r.status_code} {r.text}",
        )

        # ── Fake upsc failing (server down) → no-device, never a 500 ─────────
        config.settings.UPS_UPSC_BIN = _write_upsc("upsc-fail", _UPSC_FAIL)
        ups_service.reset_cache()
        r = client.get("/api/system/ups", headers=ADMIN)
        body = r.json()
        check(
            "upsc failure → available=false, no 500",
            r.status_code == 200 and body.get("available") is False,
            f"got {r.status_code} {r.text}",
        )

        # ── Cache: two probes within the TTL return the identical snapshot ───
        counting = Path(_tmp) / "upsc-count"
        counting.write_text(
            '#!/bin/sh\nif [ "$1" = "-l" ]; then echo fakesups; exit 0; fi\necho \'ups.status: OL\'\n',
            encoding="utf-8",
        )
        counting.chmod(counting.stat().st_mode | stat.S_IXUSR)
        config.settings.UPS_UPSC_BIN = str(counting)
        ups_service.reset_cache()
        client.get("/api/system/ups", headers=ADMIN)
        first = ups_service.probe()
        second = ups_service.probe()
        check("probe cached within TTL", first == second and first.get("available") is True, f"got {first}")

    finally:
        config.settings.UPS_UPSC_BIN = original_bin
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
