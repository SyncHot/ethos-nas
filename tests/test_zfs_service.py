#!/usr/bin/env python3
"""ZFS deep management service tests (#656).

Unit tests for backend.services.zfs_service with mocked subprocess.
API tests for admin gating on /api/storage/zfs/* endpoints.

Run: .venv/bin/python tests/test_zfs_service.py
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
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SECRET = "zfs-test-secret"
os.environ["ETHOS_JWT_SECRET"] = SECRET
_tmp = tempfile.mkdtemp(prefix="ethos-zfs-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp

import backend.config as config  # noqa: E402

config.settings.DATA_DIR = Path(_tmp)

from fastapi.testclient import TestClient  # noqa: E402
from backend.main import app  # noqa: E402
from backend.services import zfs_service  # noqa: E402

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


ADMIN = _auth("admin", "zfs-admin")
USER = _auth("user", "zfs-user")


def _cp(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ── Unit tests ───────────────────────────────────────────────────────────────


def test_list_pools():
    real_run = zfs_service._run

    def fake_run(cmd, timeout=30):
        if cmd[:2] == ["zpool", "list"]:
            return _cp(returncode=0, stdout="tank\thealthy\t1.00T\t500G\t500G\t50%\n")
        return real_run(cmd, timeout)

    zfs_service._run = fake_run
    try:
        pools = zfs_service.list_pools()
        check("list_pools returns one pool", len(pools) == 1, str(pools))
        check("list_pools fields", pools[0]["name"] == "tank" and pools[0]["health"] == "healthy", str(pools[0]))
    finally:
        zfs_service._run = real_run


def test_list_datasets():
    real_run = zfs_service._run

    def fake_run(cmd, timeout=30):
        if cmd[:2] == ["zfs", "list"]:
            return _cp(
                returncode=0,
                stdout="tank/data\t100M\t900G\t200M\t1.00x\t1.00x\t/mnt/tank/data\tfilesystem\n"
                "tank/data/child\t50M\t950G\t100M\t1.00x\t1.00x\t/mnt/tank/data/child\tfilesystem\n",
            )
        return real_run(cmd, timeout)

    zfs_service._run = fake_run
    try:
        ds = zfs_service.list_datasets()
        check("list_datasets returns two", len(ds) == 2, str(ds))
        check("list_datasets compressratio", ds[0]["compressratio"] == "1.00x", str(ds[0]))
        check("list_datasets type", ds[0]["type"] == "filesystem", str(ds[0]["type"]))
    finally:
        zfs_service._run = real_run


def test_get_pool_stats():
    real_run = zfs_service._run

    def fake_run(cmd, timeout=30):
        if cmd[:2] == ["zpool", "get"]:
            return _cp(
                returncode=0,
                stdout="tank\tcompression\toff\tlocal\ntank\tcompression\ton\tlocal\ntank\tdedup\toff\tlocal\ntank\tautoexpand\toff\tlocal\n",
            )
        return real_run(cmd, timeout)

    zfs_service._run = fake_run
    try:
        stats = zfs_service.get_pool_stats("tank")
        check("get_pool_stats compression", stats["compression"] == "on", str(stats))
        check("get_pool_stats dedup", stats["dedup"] == "off", str(stats))
        check("get_pool_stats autoexpand", stats["autoexpand"] == "off", str(stats))
    finally:
        zfs_service._run = real_run


def test_create_dataset_validation():
    try:
        zfs_service.create_dataset("no-slash")
        check("create_dataset rejects missing slash", False, "no error")
    except zfs_service.ZfsError as exc:
        check("create_dataset rejects missing slash", exc.status == 400, f"status={exc.status}")


def test_destroy_dataset_validation():
    try:
        zfs_service.destroy_dataset("badname")
        check("destroy_dataset rejects missing slash", False, "no error")
    except zfs_service.ZfsError as exc:
        check("destroy_dataset rejects missing slash", exc.status == 400, f"status={exc.status}")


def test_send_snapshot_command():
    # Mock subprocess.Popen to avoid real SSH
    real_popen = zfs_service.subprocess.Popen

    calls = []

    class FakePopen:
        def __init__(self, cmd, stdout=None, stdin=None, stderr=None):
            calls.append({"cmd": cmd, "stdout": stdout, "stdin": stdin})
            self.stdout = SimpleNamespace(close=lambda: None)
            self.returncode = 0

        def communicate(self, timeout=None):
            return (b"", b"")

    zfs_service.subprocess.Popen = FakePopen
    try:
        res = zfs_service.send_snapshot("tank/data", "snap1", "host1", "tank/backup")
        check("send_snapshot returns status sent", res["status"] == "sent", str(res))
        # Two Popen calls: send, recv
        check("send_snapshot makes two Popen calls", len(calls) == 2, f"calls={len(calls)}")
        # First call is zfs send -R
        first = calls[0]["cmd"]
        check("send_snapshot first cmd is zfs send", first[:3] == ["zfs", "send", "-R"], str(first))
        # Second call includes ssh
        second = calls[1]["cmd"]
        check("send_snapshot second cmd uses ssh", second[0] == "ssh" and "zfs" in second, str(second))
    finally:
        zfs_service.subprocess.Popen = real_popen


def test_recv_snapshot_command():
    real_popen = zfs_service.subprocess.Popen
    calls = []

    class FakePopen:
        def __init__(self, cmd, stdout=None, stdin=None, stderr=None):
            calls.append({"cmd": cmd})
            self.stdout = SimpleNamespace(close=lambda: None)
            self.returncode = 0

        def communicate(self, timeout=None):
            return (b"", b"")

    zfs_service.subprocess.Popen = FakePopen
    try:
        res = zfs_service.recv_snapshot("tank/backup", "snap1", "host1")
        check("recv_snapshot returns status received", res["status"] == "received", str(res))
        check("recv_snapshot makes two Popen calls", len(calls) == 2, f"calls={len(calls)}")
        first = calls[0]["cmd"]
        check("recv_snapshot first cmd uses ssh", first[0] == "ssh" and "zfs" in first, str(first))
        second = calls[1]["cmd"]
        check("recv_snapshot second cmd is zfs recv", second[:2] == ["zfs", "recv"], str(second))
    finally:
        zfs_service.subprocess.Popen = real_popen


# ── API authZ tests ──────────────────────────────────────────────────────────


def _fake_run(cmd, timeout=30):
    # Simulate command not found quickly
    return SimpleNamespace(returncode=1, stdout="", stderr="command not found")


def _fake_popen(*args, **kwargs):
    class Fake:
        stdout = SimpleNamespace(close=lambda: None)
        returncode = 0

        def communicate(self, timeout=None):
            return (b"", b"")

    return Fake()


def test_api_authz():
    # Patch service to avoid real subprocess calls
    real_run = zfs_service._run
    real_popen = zfs_service.subprocess.Popen
    zfs_service._run = _fake_run
    zfs_service.subprocess.Popen = lambda *a, **k: _fake_popen()
    try:
        # No JWT -> 401
        r = client.get("/api/storage/zfs/pools")
        check("GET /zfs/pools without JWT → 401", r.status_code == 401, f"HTTP {r.status_code}")

        # User token -> 403
        r = client.get("/api/storage/zfs/pools", headers=USER)
        check("GET /zfs/pools user → 403", r.status_code == 403, f"HTTP {r.status_code}")

        # Admin token -> 200 (service returns empty list when zpool missing)
        r = client.get("/api/storage/zfs/pools", headers=ADMIN)
        check("GET /zfs/pools admin → 200", r.status_code == 200, f"HTTP {r.status_code}")
        if r.status_code == 200:
            data = r.json()
            check("GET /zfs/pools admin returns pools key", "pools" in data, str(data))
    finally:
        zfs_service._run = real_run
        zfs_service.subprocess.Popen = real_popen


def test_api_create_destroy_authz():
    real_run = zfs_service._run
    real_popen = zfs_service.subprocess.Popen
    zfs_service._run = _fake_run
    zfs_service.subprocess.Popen = lambda *a, **k: _fake_popen()
    try:
        # User cannot create
        r = client.post("/api/storage/zfs/datasets/create", headers=USER, json={"name": "tank/data"})
        check("POST /zfs/datasets/create user → 403", r.status_code == 403, f"HTTP {r.status_code}")

        # Admin can reach handler (will fail with ZfsError because zfs not present, but status != 403)
        r = client.post("/api/storage/zfs/datasets/create", headers=ADMIN, json={"name": "tank/data"})
        check("POST /zfs/datasets/create admin → not 403", r.status_code != 403, f"HTTP {r.status_code}")

        # User cannot destroy
        r = client.post("/api/storage/zfs/datasets/destroy", headers=USER, json={"name": "tank/data"})
        check("POST /zfs/datasets/destroy user → 403", r.status_code == 403, f"HTTP {r.status_code}")
    finally:
        zfs_service._run = real_run
        zfs_service.subprocess.Popen = real_popen


def test_api_send_recv_authz():
    real_run = zfs_service._run
    real_popen = zfs_service.subprocess.Popen
    zfs_service._run = _fake_run
    zfs_service.subprocess.Popen = lambda *a, **k: _fake_popen()
    try:
        # User cannot send
        r = client.post(
            "/api/storage/zfs/send",
            headers=USER,
            json={"dataset": "tank/data", "snapshot": "snap1", "target_host": "host1", "target_dataset": "tank/backup"},
        )
        check("POST /zfs/send user → 403", r.status_code == 403, f"HTTP {r.status_code}")

        # Admin can reach handler
        r = client.post(
            "/api/storage/zfs/send",
            headers=ADMIN,
            json={"dataset": "tank/data", "snapshot": "snap1", "target_host": "host1", "target_dataset": "tank/backup"},
        )
        check("POST /zfs/send admin → not 403", r.status_code != 403, f"HTTP {r.status_code}")

        # User cannot recv
        r = client.post(
            "/api/storage/zfs/recv",
            headers=USER,
            json={"dataset": "tank/backup", "snapshot": "snap1", "source_host": "host1"},
        )
        check("POST /zfs/recv user → 403", r.status_code == 403, f"HTTP {r.status_code}")
    finally:
        zfs_service._run = real_run
        zfs_service.subprocess.Popen = real_popen


if __name__ == "__main__":
    print("\n[Unit tests]")
    test_list_pools()
    test_list_datasets()
    test_get_pool_stats()
    test_create_dataset_validation()
    test_destroy_dataset_validation()
    test_send_snapshot_command()
    test_recv_snapshot_command()

    print("\n[API authZ tests]")
    test_api_authz()
    test_api_create_destroy_authz()
    test_api_send_recv_authz()

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    if passed == total:
        print("ALL CHECKS PASSED")
        sys.exit(0)
    else:
        print("SOME CHECKS FAILED")
        sys.exit(1)
