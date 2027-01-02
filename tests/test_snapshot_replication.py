#!/usr/bin/env python3
"""Tests for snapshot replication parity."""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-repl-data-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = "test-secret"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.main import app
from backend.routers.auth import _create_token

ADMIN = "admin"
client = TestClient(app, raise_server_exceptions=False)
admin_headers = {"Authorization": f"Bearer {_create_token('1', ADMIN, 'admin')}"}


def test_peer_crud():
    # create peer
    resp = client.post(
        "/api/snapshots/replication/peers",
        headers=admin_headers,
        json={
            "name": "peer1",
            "host": "192.168.50.10",
            "port": 22,
            "user": "root",
            "ssh_key": "-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----",
        },
    )
    assert resp.status_code in (200, 201), f"create peer failed {resp.status_code}"
    peer = resp.json()["peer"]
    pid = peer["id"]
    # list
    resp2 = client.get("/api/snapshots/replication/peers", headers=admin_headers)
    assert resp2.status_code == 200
    peers = resp2.json()["peers"]
    assert any(p["id"] == pid for p in peers)
    # delete
    resp3 = client.delete(f"/api/snapshots/replication/peers/{pid}", headers=admin_headers)
    assert resp3.status_code == 200
    # verify removal persists
    resp4 = client.get("/api/snapshots/replication/peers", headers=admin_headers)
    assert resp4.status_code == 200
    peers_after = resp4.json()["peers"]
    assert not any(p["id"] == pid for p in peers_after), "peer still present after delete"
    print("Peer CRUD OK")


if __name__ == "__main__":
    test_peer_crud()
    print("All replication tests passed")
