#!/usr/bin/env python3
"""Docker error handling tests — 503 propagation for unreachable daemon.

Verifies that pull/prune/volume endpoints return 503 with original detail when
_get_docker raises HTTPException(503), and that real errors still return 500.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

os.environ.setdefault("ETHOS_JWT_SECRET", "docker-manager-api-secret")
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-test-docker-errors")

from fastapi import HTTPException
from fastapi.testclient import TestClient
from backend.main import app
from backend.routers import docker as docker_router
from backend.services import docker_ops

SECRET = os.environ["ETHOS_JWT_SECRET"]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _token(role: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {
                "sub": "1",
                "username": "tester",
                "role": role,
                "exp": int(time.time()) + 3600,
                "iat": int(time.time()),
            }
        ).encode()
    )
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def main() -> int:
    client = TestClient(app)
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

    original_get_docker = docker_router._get_docker

    # ---- 503 propagation tests ----
    def raise_503():
        raise HTTPException(status_code=503, detail="Docker daemon unreachable: simulated")

    docker_router._get_docker = raise_503  # type: ignore

    # pull_image
    r = client.post(
        "/api/images/pull",
        headers={"Authorization": f"Bearer {_token('admin')}"},
        json={"image": "nginx"},
    )
    ok = r.status_code == 503 and r.json().get("detail") == "Docker daemon unreachable: simulated"
    check("pull_image returns 503 with preserved detail", ok, f"{r.status_code} {r.text[:200]}")

    # prune_images
    r = client.post(
        "/api/images/prune",
        headers={"Authorization": f"Bearer {_token('admin')}"},
    )
    ok = r.status_code == 503 and r.json().get("detail") == "Docker daemon unreachable: simulated"
    check("prune_images returns 503 with preserved detail", ok, f"{r.status_code} {r.text[:200]}")

    # prune_volumes
    r = client.post(
        "/api/volumes/prune",
        headers={"Authorization": f"Bearer {_token('admin')}"},
    )
    ok = r.status_code == 503 and r.json().get("detail") == "Docker daemon unreachable: simulated"
    check("prune_volumes returns 503 with preserved detail", ok, f"{r.status_code} {r.text[:200]}")

    # list_volumes
    r = client.get(
        "/api/volumes",
        headers={"Authorization": f"Bearer {_token('admin')}"},
    )
    ok = r.status_code == 503 and r.json().get("detail") == "Docker daemon unreachable: simulated"
    check("list_volumes returns 503 with preserved detail", ok, f"{r.status_code} {r.text[:200]}")

    # Restore for regression tests
    docker_router._get_docker = original_get_docker

    # ---- Regression: real errors still return 500 ----
    # Mock a client that causes pull_with_status to raise
    class DummyClient:
        pass

    def mock_get_docker():
        return DummyClient()

    docker_router._get_docker = mock_get_docker  # type: ignore

    # Patch docker_ops.pull_with_status to raise
    original_pull = docker_ops.pull_with_status

    def raise_api_error(*args, **kwargs):
        raise RuntimeError("simulated pull error")

    docker_ops.pull_with_status = raise_api_error  # type: ignore

    r = client.post(
        "/api/images/pull",
        headers={"Authorization": f"Bearer {_token('admin')}"},
        json={"image": "nginx"},
    )
    ok = r.status_code == 500 and "Pull failed:" in r.json().get("detail", "")
    check("pull_image real error returns 500", ok, f"{r.status_code} {r.text[:200]}")

    # Restore
    docker_ops.pull_with_status = original_pull
    docker_router._get_docker = original_get_docker

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
