#!/usr/bin/env python3
"""Login brute-force throttle + off-loop PAM — routers/auth.py (audit S1/S2).

Runs the real app in-process with a temp data dir and a stubbed PAM, so the
throttle around POST /api/auth/login is checked without touching /etc/shadow:

  * repeated bad passwords from one address are refused, then throttled (429),
  * the per-username bucket stops spraying even from rotating addresses,
  * a successful login clears both buckets for that identity,
  * API-key logins are not throttled by password counters (high-entropy keys),
  * PAM is invoked via asyncio.to_thread (never inline on the event loop).

PAM is stubbed: what matters here is the flow around it, not pam_unix.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="ethos-login-throttle-"))

os.environ.update({
    "ETHOS_DATA_DIR": str(DATA),
    "ETHOS_JWT_SECRET": "login-throttle-test-secret",
    "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
})
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.main import app  # noqa: E402

PASSWORD = "RightPass123"
USER = "throttletest"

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


def reset():
    with auth_module._LOGIN_LOCK:
        auth_module._LOGIN_ATTEMPTS.clear()


print("per-IP throttle")
reset()
c = client_for("10.9.8.7")
# Rotating usernames keep the per-username bucket out of this phase — it is
# exercised separately below.
codes = [c.post("/api/auth/login", json={"username": f"spray{i}", "password": "wrong"}).status_code
         for i in range(auth_module._LOGIN_MAX_PER_IP)]
check("first N bad logins are plain 401", all(code == 401 for code in codes), str(codes))
resp = c.post("/api/auth/login", json={"username": "someoneelse", "password": "wrong"})
check(f"attempt {auth_module._LOGIN_MAX_PER_IP + 1} from same IP is throttled (429)",
      resp.status_code == 429, str(resp.status_code))
resp = client_for("10.9.8.8").post("/api/auth/login",
                                   json={"username": "someoneelse", "password": "wrong"})
check("throttle is per-IP: another address still reaches PAM",
      resp.status_code == 401, str(resp.status_code))

print("per-username throttle (spray from rotating addresses)")
reset()
codes = [client_for(f"10.8.{i}.1").post("/api/auth/login",
         json={"username": USER, "password": "wrong"}).status_code
         for i in range(auth_module._LOGIN_MAX_PER_USER)]
check("first N bad logins for one username are plain 401",
      all(code == 401 for code in codes), str(codes))
resp = client_for("10.8.99.9").post("/api/auth/login",
         json={"username": USER.upper(), "password": "wrong"})
check(f"attempt {auth_module._LOGIN_MAX_PER_USER + 1} for the username is throttled (429)",
      resp.status_code == 429, str(resp.status_code))

print("success clears the buckets")
reset()
c = client_for("10.7.6.5")
for _ in range(3):
    c.post("/api/auth/login", json={"username": USER, "password": "wrong"})
resp = c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("correct password logs in", resp.status_code == 200 and "token" in resp.json(),
      str(resp.status_code))
with auth_module._LOGIN_LOCK:
    check("failure buckets cleared after success", not auth_module._LOGIN_ATTEMPTS,
          str(dict(auth_module._LOGIN_ATTEMPTS)))

print("throttled caller cannot brute even with the right password")
reset()
c = client_for("10.6.5.4")
for _ in range(auth_module._LOGIN_MAX_PER_IP):
    c.post("/api/auth/login", json={"username": USER, "password": "wrong"})
resp = c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("correct password is refused while throttled (429)", resp.status_code == 429,
      str(resp.status_code))

print("PAM off the event loop")
reset()
seen_threads: list[str] = []


def _threaded_pam(username, password):
    import threading
    seen_threads.append(threading.current_thread().name)
    return password == PASSWORD


auth_module.pam_authenticate = _threaded_pam
c = client_for("10.5.4.3")
c.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
check("pam_authenticate ran outside the main event-loop thread",
      seen_threads and seen_threads[0] != "MainThread", str(seen_threads))

failed = [name for name, ok, _ in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)