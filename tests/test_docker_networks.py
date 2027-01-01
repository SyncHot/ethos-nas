#!/usr/bin/env python3
"""Docker networks endpoint tests.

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
os.environ.setdefault("ETHOS_DATA_DIR", "/tmp/ethos-test-docker-networks")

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


class MockNetwork:
    def __init__(self, name: str, driver: str = "bridge", scope: str = "local", containers: dict | None = None):
        self.attrs = {
            "Id": f"id-{name}",
            "Name": name,
            "Driver": driver,
            "Scope": scope,
            "Created": "2024-01-01T00:00:00Z",
            "Containers": containers or {},
            "IPAM": {"Config": [{"Subnet": "10.0.0.0/24", "Gateway": "10.0.0.1"}]},
        }

    def remove(self):
        pass


class MockNetworks:
    def __init__(self):
        self._store: dict[str, MockNetwork] = {}
        # pre-populate with a builtin and a custom network
        self._store["bridge"] = MockNetwork(
            "bridge", driver="bridge", scope="local", containers={"c1": {"Name": "container1"}}
        )
        self._store["my-net"] = MockNetwork("my-net", driver="bridge", scope="local", containers={})

    def list(self, names=None):
        if names:
            name = names[0]
            return [self._store[name]] if name in self._store else []
        return list(self._store.values())

    def create(self, name: str, driver: str = "bridge"):
        if name in self._store:
            raise Exception("already exists")
        net = MockNetwork(name, driver=driver)
        self._store[name] = net
        return net

    def get(self, name: str):
        if name in self._store:
            return self._store[name]
        raise Exception("Not found")


class MockClient:
    def __init__(self):
        self.networks = MockNetworks()


def _mock_get_docker():
    return MockClient()


def main() -> int:
    original = docker_router._get_docker
    docker_router._get_docker = _mock_get_docker  # type: ignore

    client = TestClient(app)
    results = []

    def check(name: str, ok: bool, detail: str = ""):
        results.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

    # Authz checks
    r = client.get("/api/networks")
    check("anonymous networks is 401", r.status_code == 401, str(r.status_code))

    r = client.get("/api/networks", headers={"Authorization": f"Bearer {_token('user')}"})
    check("user cannot read networks (403)", r.status_code == 403, str(r.status_code))

    r = client.get("/api/networks", headers={"Authorization": f"Bearer {_token('admin')}"})
    check("admin can read networks", r.status_code == 200, str(r.status_code))
    if r.status_code == 200:
        data = r.json()
        check("networks response has 'networks' key", "networks" in data, str(data.keys()))
        nets = data.get("networks", [])
        check("networks list non-empty", len(nets) >= 2, str(len(nets)))
        # Verify fields
        bridge = next((n for n in nets if n.get("name") == "bridge"), None)
        check("bridge network present", bridge is not None, "missing")
        if bridge:
            for k in (
                "id",
                "name",
                "driver",
                "scope",
                "subnet",
                "gateway",
                "containers",
                "created",
                "is_builtin",
                "in_use",
            ):
                check(f"bridge has {k}", k in bridge, str(bridge.keys()))
            check("bridge is_builtin true", bridge.get("is_builtin") is True, str(bridge.get("is_builtin")))
            check("bridge in_use true", bridge.get("in_use") is True, str(bridge.get("in_use")))
        my_net = next((n for n in nets if n.get("name") == "my-net"), None)
        check("my-net present", my_net is not None, "missing")
        if my_net:
            check("my-net is_builtin false", my_net.get("is_builtin") is False, str(my_net.get("is_builtin")))
            check("my-net in_use false", my_net.get("in_use") is False, str(my_net.get("in_use")))

    # POST create
    r = client.post("/api/networks", json={"name": "new-net"}, headers={"Authorization": f"Bearer {_token('admin')}"})
    check("create network succeeds", r.status_code == 200, str(r.status_code))
    if r.status_code == 200:
        data = r.json()
        check("create response ok", data.get("ok") is True, str(data))

    # POST duplicate
    r = client.post("/api/networks", json={"name": "my-net"}, headers={"Authorization": f"Bearer {_token('admin')}"})
    check("duplicate network returns 409", r.status_code == 409, str(r.status_code))

    # POST invalid name
    r = client.post("/api/networks", json={"name": "bad name!"}, headers={"Authorization": f"Bearer {_token('admin')}"})
    check("invalid name returns 400", r.status_code == 400, str(r.status_code))

    # DELETE builtin
    r = client.delete("/api/networks/bridge", headers={"Authorization": f"Bearer {_token('admin')}"})
    check("delete builtin returns 409", r.status_code == 409, str(r.status_code))

    # DELETE in-use
    r = client.delete("/api/networks/bridge", headers={"Authorization": f"Bearer {_token('admin')}"})
    check("delete in-use returns 409", r.status_code == 409, str(r.status_code))

    # DELETE unused
    r = client.delete("/api/networks/my-net", headers={"Authorization": f"Bearer {_token('admin')}"})
    check("delete unused network succeeds", r.status_code == 200, str(r.status_code))
    if r.status_code == 200:
        check("delete response ok", r.json().get("ok") is True, str(r.json()))

    # Summary
    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
