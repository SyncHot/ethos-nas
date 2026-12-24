#!/usr/bin/env python3
"""Secure SignIn guard (#453) — services/login_guard.py + the login flow.

Runs the real app in-process with a temp data dir and a stubbed PAM (same
harness as test_login_throttle.py) and checks:

  * N failed passwords from one IP create a temporary block (service unit),
  * the block escalates exponentially on repeat offences,
  * allowlisted IPs are never blocked (and skip the S1 throttle end-to-end),
  * manual unblock lifts the block,
  * every block/unblock lands in the audit log with IP and reason,
  * end-to-end: a blocked address is refused even with the correct password.

PAM is stubbed: what matters here is the guard around it, not pam_unix.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-login-guard-"))

os.environ.update(
    {
        "ETHOS_DATA_DIR": str(DATA),
        "ETHOS_JWT_SECRET": "***",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    }
)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import audit_service, login_guard  # noqa: E402

PASSWORD = "RightPass123"
USER = "guardtest"

_pam_calls: list[str] = []


def _fake_pam(username, password):
    _pam_calls.append(username)
    return password == PASSWORD and username == USER


auth_module.pam_authenticate = _fake_pam

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def client_for(ip):
    return TestClient(app, client=(ip, 5555))


def reset_guard():
    """Wipe guard state + the S1 in-memory buckets between phases."""
    login_guard._STORE.save(login_guard._default())
    with auth_module._LOGIN_LOCK:
        auth_module._LOGIN_ATTEMPTS.clear()


def audit_events(action):
    return audit_service.list_events(action=action, limit=0)["events"]


print("service unit: N failures block the IP")
reset_guard()
IP = "203.0.113.10"
cfg = login_guard.update_config(max_attempts=5, window_seconds=900)
check("config saved", cfg["max_attempts"] == 5 and cfg["enabled"] is True, str(cfg))
blocks = []
for i in range(5):
    blocks.append(login_guard.record_failure(IP, f"user{i}"))
check("first 4 failures do not block", all(b is None for b in blocks[:4]), str(blocks[:4]))
check("5th failure creates a block", blocks[4] is not None and blocks[4]["strikes"] == 1, str(blocks[4]))
active = login_guard.check(IP)
check("check() reports the active block", active is not None and active["ip"] == IP, str(active))
check("block lasts ~15 min on first offence", active and 890 <= active["remaining_seconds"] <= 900, str(active))

print("audit trail: block recorded with IP and reason")
events = audit_events("login_blocked")
mine = [e for e in events if e.get("ip") == IP]
check("login_blocked event exists for the IP", len(mine) == 1, str(events[:3]))
check("block event carries a reason", mine and "failed sign-in attempts" in (mine[0].get("detail") or ""), str(mine))

print("exponential escalation on repeat offence")
# Age the block past its expiry so check() observes it lazily.
login_guard._STORE.update(lambda d: d["blocks"].__setitem__(IP, {**d["blocks"][IP], "until": time.time() - 1}))
check("expired block is lifted by check()", login_guard.check(IP) is None)
check("expiry lands in the audit log", any(e.get("ip") == IP for e in audit_events("login_unblocked")))
for _ in range(5):
    login_guard.record_failure(IP, USER)
second = login_guard.check(IP)
check(
    "repeat offence doubles the lockout (30 min)", second and 1790 <= second["remaining_seconds"] <= 1800, str(second)
)
check("strikes escalate to 2", second and second["strikes"] == 2, str(second))

print("manual unblock")
check("unblock reports removal", login_guard.unblock(IP) is True)
check("check() is clean after unblock", login_guard.check(IP) is None)
check("unblock lands in the audit log", any(e.get("ip") == IP for e in audit_events("login_unblocked")))
check("unblock of a clean IP is a no-op", login_guard.unblock(IP) is False)

print("allowlist: trusted IPs are never blocked")
reset_guard()
TRUSTED = "192.0.2.44"
login_guard.update_config(allowlist=[TRUSTED, "198.51.100.0/24"])
check("is_allowlisted single IP", login_guard.is_allowlisted(TRUSTED))
check("is_allowlisted CIDR member", login_guard.is_allowlisted("198.51.100.77"))
check("other IPs are not allowlisted", not login_guard.is_allowlisted(IP))
for _ in range(8):
    login_guard.record_failure(TRUSTED, USER)
check("allowlisted IP is not blocked after 8 failures", login_guard.check(TRUSTED) is None)

print("end-to-end: blocked address refused even with the right password")
reset_guard()
login_guard.update_config(max_attempts=5, allowlist=[])
c = client_for(IP)
# Rotating usernames keep the S1 per-username bucket (5) out of this phase —
# the guard's per-IP block must be what answers here.
codes = [c.post("/api/auth/login", json={"username": f"spray{i}", "password": "wrong"}).status_code for i in range(5)]
check("first 5 bad logins are plain 401", all(code == 401 for code in codes), str(codes))
resp = c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("correct password refused while blocked (429)", resp.status_code == 429, str(resp.status_code))
check(
    "429 detail mentions the temporary block",
    "temporarily blocked" in (resp.json().get("detail") or ""),
    str(resp.json()),
)

print("end-to-end: allowlisted IP skips guard and throttle")
reset_guard()
login_guard.update_config(allowlist=[TRUSTED])
c = client_for(TRUSTED)
codes = [c.post("/api/auth/login", json={"username": USER, "password": "wrong"}).status_code for _ in range(8)]
check("8 bad logins from a trusted IP stay 401 (no 429)", all(code == 401 for code in codes), str(codes))
resp = c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("trusted IP can still log in", resp.status_code == 200 and "token" in resp.json(), str(resp.status_code))

print("end-to-end: successful login clears the guard state")
reset_guard()
c = client_for(IP)
for _ in range(4):
    c.post("/api/auth/login", json={"username": USER, "password": "wrong"})
resp = c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("login succeeds below the threshold", resp.status_code == 200, str(resp.status_code))
check(
    "guard failures cleared after success",
    login_guard.check(IP) is None and not login_guard._load()["failures"].get(IP),
)

print("config validation")
reset_guard()
try:
    login_guard.update_config(max_attempts=1)
    check("max_attempts below minimum rejected", False)
except ValueError:
    check("max_attempts below minimum rejected", True)
try:
    login_guard.update_config(allowlist=["not-an-ip"])
    check("invalid allowlist entry rejected", False)
except ValueError:
    check("invalid allowlist entry rejected", True)

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
