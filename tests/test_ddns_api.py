#!/usr/bin/env python3
"""Built-in DDNS updater API (#146) — guard test.

Boots its own instance with a temporary DATA_DIR (like test_shutdown_policy_api.py):
  - /api/ddns/* requires a JWT + admin (401/403),
  - the default config is safe: enabled=false,
  - invalid payloads are rejected with 400 (bad provider, custom URL without
    {ip}, non-http scheme, missing hostname, out-of-range interval),
  - a valid PUT persists to the json_store file under DATA_DIR and the secret
    is encrypted at rest + masked as ******** over the API (never plaintext),
  - an empty/masked secret on PUT keeps the stored one,
  - run_check semantics with instrumented fetchers: skipped while disabled,
    update only when the IP changed, failures recorded in status/history,
  - POST /test runs one cycle and answers 200 {ok: …} (probe semantics).

Run: .venv/bin/python tests/test_ddns_api.py
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SECRET = "ddns-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET

_tmp = tempfile.mkdtemp(prefix="ethos-ddns-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import ddns_service  # noqa: E402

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


ADMIN = _auth("admin", "root")
USER = _auth("user", "marcin")

CUSTOM = {
    "enabled": True,
    "provider": "custom",
    "hostname": "",
    "update_url": "https://example.org/nic/update?ip={ip}&host={host}",
    "username": "user1",
    "secret": "s3cr3t-token",
    "interval_minutes": 5,
}


def main() -> int:
    try:
        # ── Auth ──────────────────────────────────────────────────────────────
        for method, path in (
            ("get", "/api/ddns/config"),
            ("put", "/api/ddns/config"),
            ("get", "/api/ddns/status"),
            ("post", "/api/ddns/test"),
        ):
            kwargs = {"json": CUSTOM} if method == "put" else {}
            r = getattr(client, method)(path, **kwargs)
            check(f"{method.upper()} {path} without token → 401", r.status_code == 401, f"got {r.status_code}")
            r = getattr(client, method)(path, headers=USER, **kwargs)
            check(f"{method.upper()} {path} as non-admin → 403", r.status_code == 403, f"got {r.status_code}")

        # ── Safe defaults ─────────────────────────────────────────────────────
        r = client.get("/api/ddns/config", headers=ADMIN)
        cfg = (r.json() or {}).get("config") or {}
        check(
            "default config is safe (disabled, custom)",
            r.status_code == 200 and cfg.get("enabled") is False and cfg.get("provider") == "custom",
            f"got {cfg}",
        )

        # ── Validation → 400 ──────────────────────────────────────────────────
        bad_payloads = {
            "bad provider": {**CUSTOM, "provider": "fake"},
            "custom without URL": {**CUSTOM, "update_url": ""},
            "URL without {ip}": {**CUSTOM, "update_url": "https://example.org/nic"},
            "non-http scheme": {**CUSTOM, "update_url": "file:///etc/passwd"},
            "duckdns without hostname": {**CUSTOM, "provider": "duckdns", "update_url": ""},
            "interval too small": {**CUSTOM, "interval_minutes": 0},
            "interval too large": {**CUSTOM, "interval_minutes": 99999},
        }
        for name, payload in bad_payloads.items():
            r = client.put("/api/ddns/config", headers=ADMIN, json=payload)
            check(f"PUT rejects {name} → 400", r.status_code == 400, f"got {r.status_code} {r.text[:120]}")

        # ── Valid PUT: persistence + secret masking ───────────────────────────
        r = client.put("/api/ddns/config", headers=ADMIN, json=CUSTOM)
        body = r.json() or {}
        check("valid PUT → 200 ok", r.status_code == 200 and body.get("ok") is True, f"got {r.status_code} {body}")
        check("API masks the secret", (body.get("config") or {}).get("secret") == "********", f"got {body}")

        store_file = Path(_tmp) / "ddns.json"
        stored = json.loads(store_file.read_text()) if store_file.exists() else {}
        stored_secret = str((stored.get("config") or {}).get("secret") or "")
        check(
            "secret encrypted at rest (not plaintext)",
            bool(stored_secret) and "s3cr3t-token" not in stored_secret,
            f"stored={stored_secret[:24]!r}",
        )

        # Empty secret on a second PUT keeps the stored one.
        r = client.put("/api/ddns/config", headers=ADMIN, json={**CUSTOM, "secret": ""})
        stored_after = json.loads(store_file.read_text()) if store_file.exists() else {}
        check(
            "empty secret keeps the stored one",
            (stored_after.get("config") or {}).get("secret") == stored_secret,
        )

        # ── run_check semantics (instrumented fetchers, no network) ──────────
        original_fetch = ddns_service.fetch_public_ip
        original_send = ddns_service._send_update
        try:
            calls: list[tuple] = []

            def fake_fetch() -> str:
                return "203.0.113.7"

            def fake_send(url: str, headers: dict) -> tuple[bool, str]:
                calls.append((url, dict(headers)))
                return True, "good"

            ddns_service.fetch_public_ip = fake_fetch  # type: ignore[assignment]
            ddns_service._send_update = fake_send  # type: ignore[assignment]

            # Disabled + not forced → skipped.
            client.put("/api/ddns/config", headers=ADMIN, json={**CUSTOM, "enabled": False})
            res = ddns_service.run_check()
            check("disabled run_check is skipped", res.get("skipped") is True and not calls, f"got {res}")

            # Enabled, IP unknown → update pushed with the templated URL.
            client.put("/api/ddns/config", headers=ADMIN, json=CUSTOM)
            res = ddns_service.run_check()
            check(
                "first run updates the record",
                res.get("updated") is True and len(calls) == 1,
                f"got {res} calls={calls}",
            )
            if calls:
                url, headers = calls[-1]
                check(
                    "custom URL got the real IP + Basic auth",
                    "ip=203.0.113.7" in url and headers.get("Authorization", "").startswith("Basic "),
                    f"url={url}",
                )
            status = ddns_service.get_status()
            check(
                "status records last_ip/result",
                status.get("last_ip") == "203.0.113.7" and status.get("last_result") == "updated",
                f"got {status}",
            )

            # Same IP again → no second update.
            calls.clear()
            res = ddns_service.run_check()
            check(
                "unchanged IP does not update",
                res.get("updated") is False and not calls and res.get("ok") is True,
                f"got {res} calls={calls}",
            )

            # Provider failure → recorded, ok=False.
            ddns_service._send_update = lambda url, headers: (False, "provider returned HTTP 403")  # type: ignore[assignment]
            res = ddns_service.run_check(force=True)
            status = ddns_service.get_status()
            check(
                "failed update recorded in status",
                res.get("ok") is False
                and status.get("last_result") == "failed"
                and "403" in str(status.get("last_error")),
                f"got {res} {status}",
            )

            # duckdns URL building uses the decrypted token.
            client.put(
                "/api/ddns/config",
                headers=ADMIN,
                json={
                    **CUSTOM,
                    "provider": "duckdns",
                    "hostname": "nas.example.duckdns.org",
                    "update_url": "",
                    "username": "",
                },
            )
            # public_config masks the secret; build from the stored config instead.
            stored_cfg = dict(ddns_service._STORE.load()["config"])
            url, _headers = ddns_service._build_update_request(stored_cfg, "198.51.100.9")
            check(
                "duckdns URL embeds hostname/token/ip",
                "domains=nas.example.duckdns.org" in url and "token=s3cr3t-token" in url and "ip=198.51.100.9" in url,
                f"url={url}",
            )
        finally:
            ddns_service.fetch_public_ip = original_fetch  # type: ignore[assignment]
            ddns_service._send_update = original_send  # type: ignore[assignment]

        # ── POST /test (probe semantics, instrumented) ────────────────────────
        try:
            ddns_service.fetch_public_ip = lambda: "203.0.113.7"  # type: ignore[assignment]
            ddns_service._send_update = lambda url, headers: (True, "good")  # type: ignore[assignment]
            client.put("/api/ddns/config", headers=ADMIN, json=CUSTOM)
            r = client.post("/api/ddns/test", headers=ADMIN)
            body = r.json() or {}
            check(
                "POST /test → 200 ok:true",
                r.status_code == 200 and body.get("ok") is True,
                f"got {r.status_code} {body}",
            )
        finally:
            ddns_service.fetch_public_ip = original_fetch  # type: ignore[assignment]
            ddns_service._send_update = original_send  # type: ignore[assignment]

        # Incomplete custom config in the store (PUT validation would reject
        # it, so mutate directly) → 400 before any network call.
        ddns_service._STORE.update(lambda d: (d["config"].update({"provider": "custom", "update_url": ""}), d)[1])
        r = client.post("/api/ddns/test", headers=ADMIN)
        check("POST /test without URL → 400", r.status_code == 400, f"got {r.status_code}")

        # ── GET /status shape ─────────────────────────────────────────────────
        r = client.get("/api/ddns/status", headers=ADMIN)
        status = (r.json() or {}).get("status") or {}
        check(
            "GET /status returns history + timestamps",
            r.status_code == 200 and isinstance(status.get("history"), list) and "last_check_at" in status,
            f"got {r.status_code}",
        )
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
