#!/usr/bin/env python3
"""TOTP two-factor tests (#188).

Covers the three acceptance criteria of ethos-nas#188:

  * enrollment (QR + secret + recovery codes shown once) via /api/auth/totp/*,
  * login second factor — with TOTP enabled POST /api/auth/login requires a
    valid current code; wrong/expired codes are rejected and the existing
    login rate limiting still applies,
  * recovery codes are single-use (consumed on success).

PAM is stubbed (like tests/test_login_throttle.py): what matters here is the
flow around it, not pam_unix.
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-totp-"))

SECRET = "totp-test-secret"
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = SECRET
os.environ["ETHOS_PACKAGES_DEFAULT_SOURCE"] = "0"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
import backend.routers.auth as auth_module  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import totp_service, users_store  # noqa: E402

PASSWORD = "***"
USER = "totptest"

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


def _token(username: str = USER, role: str = "user", uid: str = "42") -> str:
    """Mint a JWT carrying the account's *current* token epoch (audit S8)."""
    record = users_store.find_username(username) or {}
    epoch = users_store.token_epoch_of(record)

    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = encode(
        json.dumps(
            {
                "sub": uid,
                "username": username,
                "role": role,
                "e": epoch,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    signature = encode(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _auth() -> dict:
    return {"Authorization": f"Bearer {_token()}"}


def main() -> int:
    client = TestClient(app)

    # ── 0. RFC 6238 vectors (SHA-1, last 6 digits of appendix B values) ─────
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32("12345678901234567890")
    vectors_ok = all(
        totp_service.totp_at(rfc_secret, ts) == expected
        for ts, expected in [(59, "287082"), (1234567890, "005924"), (2000000000, "279037")]
    )
    check("RFC 6238 test vectors", vectors_ok)

    # Seed the account exactly like a registered login would.
    users_store.save(
        [
            {
                "id": "42",
                "username": USER,
                "role": "user",
                "status": users_store.STATUS_ACTIVE,
                "created_at": "2026-12-19T00:00:00Z",
                "last_login": None,
            }
        ]
    )

    # ── 1. Status before enrollment ──────────────────────────────────────────
    res = client.get("/api/auth/totp/status", headers=_auth())
    check("status requires auth", client.get("/api/auth/totp/status").status_code == 401)
    check("status disabled initially", res.status_code == 200 and res.json()["enabled"] is False, str(res.text))

    # ── 2. Enrollment: QR + secret, confirmation with a wrong code fails ────
    res = client.post("/api/auth/totp/enroll", headers=_auth())
    material = res.json() if res.status_code == 200 else {}
    check(
        "enroll returns secret + otpauth URI + QR svg",
        res.status_code == 200
        and material.get("secret")
        and str(material.get("otpauth_uri", "")).startswith("otpauth://totp/")
        and "<svg" in str(material.get("qr_svg", "")),
        str(res.text)[:200],
    )
    pending = totp_service.status(USER)
    check("enrollment stays disabled until confirmed", pending["enabled"] is False)

    res = client.post("/api/auth/totp/enable", headers=_auth(), json={"code": "000000"})
    check("enable rejects a wrong code", res.status_code == 400, str(res.text))
    check("still disabled after wrong code", totp_service.status(USER)["enabled"] is False)

    # ── 3. Confirm with the real current code → recovery codes shown once ───
    record = users_store.find_username(USER) or {}
    pending_secret = str((record.get("totp") or {}).get("pending_secret") or "")
    check("pending secret stored", bool(pending_secret))
    good_code = totp_service.totp_code(pending_secret)
    res = client.post("/api/auth/totp/enable", headers=_auth(), json={"code": good_code})
    body = res.json() if res.status_code == 200 else {}
    codes = body.get("recovery_codes") or []
    check(
        "enable succeeds and returns recovery codes once",
        res.status_code == 200 and len(codes) == totp_service.RECOVERY_COUNT,
        str(res.text)[:200],
    )
    state = totp_service.status(USER)
    check("enabled after confirmation", state["enabled"] is True)
    check("recovery counter = 8", state["recovery_remaining"] == totp_service.RECOVERY_COUNT, str(state))

    # The plaintext codes must never be stored — only SHA-256 hashes.
    record = users_store.find_username(USER) or {}
    stored = (record.get("totp") or {}).get("recovery") or []
    check(
        "recovery codes stored hashed only",
        all(len(str(h)) == 64 for h in stored) and not any(c in stored for c in codes),
    )

    # ── 4. Login second factor ───────────────────────────────────────────────
    res = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
    body = res.json() if res.status_code != 200 else {}
    check(
        "login without code → 401 totp_required",
        res.status_code == 401 and body.get("totp_required") is True,
        f"{res.status_code} {res.text}",
    )

    res = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": "123456"})
    check(
        "login with wrong code → 401 invalid two-factor code",
        res.status_code == 401 and "two-factor" in str(res.json().get("detail", "")).lower(),
        f"{res.status_code} {res.text}",
    )

    # Wrong codes count against the throttle: 5 per username per window. The
    # attempt above already used one; four more exhaust the bucket, then 429.
    for _ in range(4):
        client.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": "123456"})
    res = client.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": "123456"})
    check("wrong TOTP codes hit the login rate limit (429)", res.status_code == 429, str(res.status_code))

    # The per-username bucket is now saturated (by design — that is the AC).
    # Reset it so the remaining checks can exercise the success paths.
    auth_module._LOGIN_ATTEMPTS.clear()

    fresh = TestClient(app, client=("10.99.0.7", 5555))
    code = totp_service.totp_code(pending_secret)
    res = fresh.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": code})
    check(
        "login with correct TOTP code → 200 + token",
        res.status_code == 200 and bool(res.json().get("token")),
        str(res.text)[:200],
    )

    # ── 5. Recovery codes are single-use ─────────────────────────────────────
    recovery = TestClient(app, client=("10.99.0.8", 5555))
    res = recovery.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": codes[0]})
    check("recovery code logs in", res.status_code == 200 and bool(res.json().get("token")), str(res.text)[:200])
    check(
        "recovery counter decremented",
        totp_service.status(USER)["recovery_remaining"] == totp_service.RECOVERY_COUNT - 1,
    )

    again = TestClient(app, client=("10.99.0.9", 5555))
    res = again.post("/api/auth/login", json={"username": USER, "password": PASSWORD, "totp": codes[0]})
    check("recovery code is single-use (second attempt rejected)", res.status_code == 401, str(res.status_code))

    # ── 6. Disable requires the password; then login works without a code ───
    res = client.post("/api/auth/totp/disable", headers=_auth(), json={"password": "WrongPass999!"})
    check("disable rejects a wrong password", res.status_code == 401, str(res.status_code))
    res = client.post("/api/auth/totp/disable", headers=_auth(), json={"password": PASSWORD})
    check(
        "disable succeeds with the password",
        res.status_code == 200 and res.json().get("enabled") is False,
        str(res.text),
    )
    check("status disabled after disable", totp_service.status(USER)["enabled"] is False)

    plain = TestClient(app, client=("10.99.0.10", 5555))
    res = plain.post("/api/auth/login", json={"username": USER, "password": PASSWORD})
    check(
        "login works without a code after disable",
        res.status_code == 200 and bool(res.json().get("token")),
        str(res.text)[:200],
    )

    # ── 7. No secrets in logs (hard rule) ────────────────────────────────────
    log_file = DATA_DIR / "logs" / "events.jsonl"
    leaked = False
    if log_file.exists():
        content = log_file.read_text(encoding="utf-8", errors="replace")
        leaked = any(secret in content for secret in [pending_secret, *codes])
    check("no TOTP secrets/recovery codes in event logs", not leaked)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
