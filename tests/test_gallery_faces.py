#!/usr/bin/env python3
"""End-to-end test — Photos faces endpoints (GET /api/gallery/faces,
POST /api/gallery/faces/name). Issue #157.

Boots its own isolated instance (throwaway port + DATA_DIR + test JWT secret —
the pattern of tests/test_security_invariants.py), so it runs identically on
the host and on the QA VM and needs no PAM account or external fixture.

Covers the HTTP layer:
  A. Security: no JWT → 401 on both endpoints (middleware gate); a user-role
     token is accepted (the router-level path scope is inherited from the
     gallery domain).
  B. Graceful degradation (AC2): with the ethos-photos-ml engine package not
     installed, GET /faces answers 200 {"engine":{"available":false},
     "clusters":[]} — no crash; POST /faces/name answers 503
     engine_unavailable; an over-long name is rejected by validation (422).

The deterministic cluster/naming/persistence/scope paths are covered
in-process by tests/test_photos_ml_service.py (stub engine); the real ML
engine needs face photos and a heavy package venv, which this HTTP-layer test
does not require.

Self-cleaning: throwaway DATA_DIR removed at the end; no fixtures created.

Run:  .venv/bin/python tests/test_gallery_faces.py
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = "faces-test-secret"

_OWN_DATA = not os.environ.get("ETHOS_DATA_DIR")
if _OWN_DATA:
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-faces-")

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str = "user") -> str:
    """Mint a JWT for the instance this test boots (known ETHOS_JWT_SECRET)."""
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": "faces-tester",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _call(base: str, method: str, path: str, token=None, body=None):
    """JSON API call; returns (status, parsed body or None)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"{}")
            except ValueError:
                return resp.status, None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, None
    except OSError:
        return 0, None


def _wait_ready(base: str, proc: subprocess.Popen, timeout: float = 40.0) -> bool:
    """Ready once /api/system/status answers 401 (auth required)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _call(base, "GET", "/api/system/status")[0] == 401:
            return True
        time.sleep(0.3)
    return False


CLUSTER_KEYS = {"id", "name", "named", "representative", "size", "faces", "members", "thumb"}


def main() -> int:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    data_dir = Path(os.environ["ETHOS_DATA_DIR"])
    env = {**os.environ, "ETHOS_PORT": str(port), "ETHOS_JWT_SECRET": SECRET}
    log = open(data_dir / "server.log", "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        if not _wait_ready(base, proc):
            print((data_dir / "server.log").read_text()[-2000:])
            check("isolated instance started", False)
            return 1

        print("A. Security — JWT required")
        code, _ = _call(base, "GET", "/api/gallery/faces")
        check("GET /faces without JWT → 401", code == 401, f"got {code}")
        code, _ = _call(base, "POST", "/api/gallery/faces/name", body={"cluster_id": 1, "name": "X"})
        check("POST /faces/name without JWT → 401", code == 401, f"got {code}")

        print("B. Faces endpoints — engine availability branches")
        tok = _token("user")
        code, body = _call(base, "GET", "/api/gallery/faces", token=tok)
        check("GET /faces (user token) → 200", code == 200, f"got {code}: {body}")
        clusters = (body or {}).get("clusters") if isinstance(body, dict) else None
        shape_ok = isinstance(clusters, list)
        check("GET /faces shape {engine, clusters}", shape_ok, str(body))
        engine_ok = bool((body or {}).get("engine", {}).get("available")) if shape_ok else False
        if shape_ok and not engine_ok:
            # Graceful degradation: empty faces, no crash (AC2). The engine
            # package is not installed on test targets.
            check("engine absent → clusters == []", clusters == [], str(clusters))
        elif shape_ok:
            # Engine present (a host that runs the package): contract + privacy.
            members_ok = all(CLUSTER_KEYS <= set(c) for c in clusters)
            priv_ok = all(not str(m).endswith(".ethos.enc") for c in clusters for m in (c.get("members") or []))
            check("engine present → cluster shape", members_ok)
            check("engine present → no .ethos.enc members", priv_ok)

        code, body = _call(
            base, "POST", "/api/gallery/faces/name", token=tok, body={"cluster_id": 987654, "name": "Test"}
        )
        if code == 503:
            check(
                "engine absent → name 503 engine_unavailable",
                (body or {}).get("detail") == "engine_unavailable",
                str(body),
            )
        elif code == 404:
            check(
                "unknown cluster → 404",
                (body or {}).get("detail") in ("unknown_cluster", "cluster_not_visible"),
                str(body),
            )
        else:
            check("POST /faces/name unexpected status", False, f"{code}: {body}")

        code, _ = _call(base, "POST", "/api/gallery/faces/name", token=tok, body={"cluster_id": 1, "name": "x" * 500})
        check("over-long name rejected (422) or engine-gated (404/503)", code in (404, 422, 503), f"got {code}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        if _OWN_DATA:
            shutil.rmtree(os.environ.get("ETHOS_DATA_DIR", ""), ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
