#!/usr/bin/env python3
"""Docker stats endpoint tests.

Unit test with fake docker-py client and authz checks.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

os.environ.setdefault("ETHOS_JWT_SECRET", "docker-manager-api-secret")
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-test-docker-stats")

from fastapi.testclient import TestClient
from backend.main import app
from backend.routers import docker as docker_router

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


class MockContainer:
    def __init__(self, name: str, short_id: str, status: str):
        self.name = name
        self.short_id = short_id
        self.status = status

    def stats(self, stream=True):
        # Return a generator yielding a single snapshot
        def gen():
            yield {
                "cpu_stats": {
                    "cpu_usage": {"total_usage": 1_000_000},
                    "system_cpu_usage": 2_000_000,
                    "online_cpus": 2,
                },
                "precpu_stats": {
                    "cpu_usage": {"total_usage": 500_000},
                    "system_cpu_usage": 1_000_000,
                },
                "memory_stats": {"usage": 512 * 1024 * 1024, "limit": 1024 * 1024 * 1024},
                "networks": {"eth0": {"rx_bytes": 12_345, "tx_bytes": 67_890}},
            }

        return gen()


class MockContainers:
    def list(self, all=True):
        return [
            MockContainer("c1", "abc123", "running"),
            MockContainer("c2", "def456", "exited"),
        ]

    def get(self, name):
        if name == "c1":
            return MockContainer("c1", "abc123", "running")
        raise Exception("Not found")


class MockClient:
    containers = MockContainers()


def _mock_get_docker():
    return MockClient()


def main() -> int:
    # Patch the lazy client accessor
    original = docker_router._get_docker
    docker_router._get_docker = _mock_get_docker  # type: ignore

    client = TestClient(app)

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

    # Authz checks
    r = client.get("/api/docker/stats")
    check("anonymous stats is 401", r.status_code == 401, str(r.status_code))

    r = client.get("/api/docker/stats", headers={"Authorization": f"Bearer {_token('user')}"})
    check("user cannot read stats (403)", r.status_code == 403, str(r.status_code))

    r = client.get("/api/docker/stats", headers={"Authorization": f"Bearer {_token('admin')}"})
    check("admin can read stats", r.status_code == 200, str(r.status_code))
    if r.status_code == 200:
        data = r.json()
        check("stats response has 'stats' key", "stats" in data, str(data.keys()))
        stats = data.get("stats", [])
        check("stats list non-empty", len(stats) >= 1, str(len(stats)))
        # Verify fields for running container
        c1 = next((s for s in stats if s.get("name") == "c1"), None)
        check("c1 present", c1 is not None, str([s["name"] for s in stats]))
        if c1:
            for k in ("cpu_percent", "mem_usage", "mem_limit", "mem_percent", "net_rx_bytes", "net_tx_bytes"):
                check(f"c1 has {k}", k in c1, str(c1.keys()))
            # Expected values from mock
            check("c1 cpu_percent > 0", c1.get("cpu_percent", 0) > 0, str(c1.get("cpu_percent")))
            check("c1 mem_percent ~50", abs((c1.get("mem_percent") or 0) - 50.0) < 0.1, str(c1.get("mem_percent")))
            check("c1 net_rx_bytes", c1.get("net_rx_bytes") == 12345, str(c1.get("net_rx_bytes")))
        # Stopped container should have zeros/None
        c2 = next((s for s in stats if s.get("name") == "c2"), None)
        check("c2 present", c2 is not None)
        if c2:
            check("c2 cpu_percent zero", c2.get("cpu_percent") == 0.0, str(c2.get("cpu_percent")))
            check("c2 mem_usage None", c2.get("mem_usage") is None, str(c2.get("mem_usage")))

    # Filter by names
    r = client.get(
        "/api/docker/stats?names=c1",
        headers={"Authorization": f"Bearer {_token('admin')}"},
    )
    check("filter by name returns 200", r.status_code == 200, str(r.status_code))
    if r.status_code == 200:
        data = r.json()
        stats = data.get("stats", [])
        check("filter returns only c1", len(stats) == 1 and stats[0]["name"] == "c1", str(stats))

    # Restore
    docker_router._get_docker = original

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
