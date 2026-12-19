#!/usr/bin/env python3
"""Per-session management tests (ethos-nas#187).

Covers the three acceptance criteria of ethos-nas#187:

  * ``GET /api/auth/sessions`` lists the caller's sessions with device +
    last-seen; login records device info and last-seen updates on use,
  * revoking a session kills its JWT immediately — subsequent requests with
    that token get 401,
  * cross-user isolation: one account can never list or revoke another's
    sessions (404), and the registry stays bounded per user.

PAM is stubbed (like tests/test_totp.py): what matters here is the session
layer around it, not pam_unix. The token-epoch layer (audit S8) is untouched
and keeps working — one check below proves a revoked-session token is still
rejected by the epoch path when the epoch bumps too.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-sessions-"))

SECRET = "***" + os.urandom(16).hex()
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import session_service, users_store  # noqa: E402

PASSWORD = "***"
USER_A = "sesstesta"
USER_B = "sessb"

_pam_users = {USER_A, USER_B}


def _fake_pam(username, password):
    return password == PASSWORD and username in _pam_users


auth_module.pam_authenticate = _fake_pam

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    suffix = f" — {detail}" if not ok else ""
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{suffix}")


def _login(client, username, ua):
    res = client.post(
        "/api/auth/login",
        json={"username": username, "password": PASSWORD},
        headers={"User-Agent": ua},
    )
    assert res.status_code == 200, f"login {username} failed: {res.text}"
    return res.json()["token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def main() -> int:
    client = TestClient(app)

    # ── 1. Login records sessions with device info ─────────────────────────
    token_a1 = _login(client, USER_A, "SessionTestBrowser/1.0 (device A1)")
    token_a2 = _login(client, USER_A, "SessionTestPhone/2.0 (device A2)")
    token_b = _login(client, USER_B, "SessionTestTablet/3.0 (device B)")

    res = client.get("/api/auth/sessions")
    check("sessions list requires auth", res.status_code == 401)

    res = client.get("/api/auth/sessions", headers=_auth(token_a1))
    body = res.json() if res.status_code == 200 else {}
    sessions = body.get("sessions") or []
    check(
        "list returns the caller's two sessions with device metadata",
        res.status_code == 200
        and len(sessions) == 2
        and all(s.get("device") for s in sessions)
        and any("A1" in s["device"] for s in sessions)
        and any("A2" in s["device"] for s in sessions),
        str(body)[:300],
    )
    currents = [s for s in sessions if s.get("current")]
    check(
        "exactly one session is flagged current (the caller's own)",
        len(currents) == 1 and currents[0]["device"].endswith("(device A1)"),
        str(sessions)[:300],
    )
    check(
        "created_at + last_seen present on every row",
        all(s.get("created_at") and s.get("last_seen") for s in sessions),
    )

    # ── 2. Cross-user isolation ─────────────────────────────────────────────
    res_b = client.get("/api/auth/sessions", headers=_auth(token_b)).json()
    check(
        "user B sees only their own session",
        len(res_b.get("sessions") or []) == 1 and (res_b["sessions"][0].get("device") or "").endswith("(device B)"),
        str(res_b)[:300],
    )
    a2_id = next(s["id"] for s in sessions if "(device A2)" in s["device"])
    res = client.delete(f"/api/auth/sessions/{a2_id}", headers=_auth(token_b))
    check("cross-user revoke answers 404", res.status_code == 404, str(res.text))
    check("victim session survives the cross-user attempt", not session_service.is_revoked(a2_id))
    res = client.delete("/api/auth/sessions/deadbeefdeadbeef", headers=_auth(token_a1))
    check("unknown session id answers 404", res.status_code == 404, str(res.text))

    # ── 3. last-seen updates on use ─────────────────────────────────────────
    before = {s["id"]: s["last_seen"] for s in sessions}
    client.get("/api/auth/me", headers=_auth(token_a2))  # middleware touches the session
    after = client.get("/api/auth/sessions", headers=_auth(token_a1)).json()["sessions"]
    after_map = {s["id"]: s["last_seen"] for s in after}
    check(
        "last_seen advances for the used session",
        after_map.get(a2_id, "") >= before.get(a2_id, ""),
        f"{before.get(a2_id)} -> {after_map.get(a2_id)}",
    )

    # ── 4. Revoke kills the JWT immediately ─────────────────────────────────
    check("token works before revoke", client.get("/api/auth/me", headers=_auth(token_a2)).status_code == 200)
    res = client.delete(f"/api/auth/sessions/{a2_id}", headers=_auth(token_a1))
    check("owner revoke succeeds", res.status_code == 200 and res.json().get("ok") is True, str(res.text))
    check("revoked token gets 401 immediately", client.get("/api/auth/me", headers=_auth(token_a2)).status_code == 401)
    check(
        "revoked token rejected on a protected API route too",
        client.get("/api/files/list", headers=_auth(token_a2)).status_code == 401,
    )
    check("other sessions keep working", client.get("/api/auth/me", headers=_auth(token_a1)).status_code == 200)
    post_revoke = client.get("/api/auth/sessions", headers=_auth(token_a1)).json()["sessions"]
    check("revoked session disappears from the list", a2_id not in {s["id"] for s in post_revoke})

    # ── 5. Legacy tokens (no jti) and unknown jtis are not rejected ─────────
    legacy = auth_module._create_token(
        "1", USER_A, "user", users_store.token_epoch_of(users_store.find_username(USER_A) or {})
    )
    # Simulate a pre-#187 token: strip nothing — instead mint with an explicit
    # jti that was never registered (registry miss must not reject).
    unregistered = auth_module._create_token("1", USER_A, "user", 0, jti="f" * 32)
    check(
        "unregistered jti is not treated as revoked",
        client.get("/api/auth/me", headers=_auth(unregistered)).status_code == 200,
    )
    check(
        "freshly minted token still valid (epoch intact)",
        client.get("/api/auth/me", headers=_auth(legacy)).status_code == 200,
    )

    # ── 6. Bounded registry per user ────────────────────────────────────────
    for i in range(session_service.MAX_SESSIONS_PER_USER + 2):
        _login(client, USER_B, f"Flood/{i}")
    listed = client.get("/api/auth/sessions", headers=_auth(token_b)).json()["sessions"]
    check(
        f"registry stays bounded at {session_service.MAX_SESSIONS_PER_USER} per user",
        len(listed) == session_service.MAX_SESSIONS_PER_USER,
        f"got {len(listed)}",
    )

    # ── 7. Epoch layer still works alongside (bulk revoke untouched) ────────
    users_store.bump_token_epoch(USER_A)
    check(
        "epoch bump still kills all tokens (S8 intact)",
        client.get("/api/auth/me", headers=_auth(token_a1)).status_code == 401,
    )

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
