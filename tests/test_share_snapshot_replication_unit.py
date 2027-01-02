#!/usr/bin/env python3
"""Unit tests for share_snapshot_replication service."""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-repl-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
os.environ["ETHOS_JWT_SECRET"] = "test-secret"
sys.path.insert(0, str(ROOT))

from backend.services import share_snapshot_replication as repl


def test_delete_peer_persists():
    # add a peer directly via service
    peer = repl.add_peer(
        name="peer1",
        host="192.168.50.10",
        port=22,
        user="root",
        ssh_key="-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----",
        actor="admin",
    )
    pid = peer["id"]
    # verify it exists
    peers = repl.list_peers()
    assert any(p["id"] == pid for p in peers), "peer not added"
    # delete
    res = repl.delete_peer(pid, actor="admin")
    assert res.get("ok") is True
    # verify removal from store (persisted)
    peers_after = repl.list_peers()
    assert not any(p["id"] == pid for p in peers_after), "peer still present after delete"
    # verify file content
    store_path = DATA_DIR / "share_snapshot_replication.json"
    assert store_path.exists(), "store file missing"
    import json

    data = json.loads(store_path.read_text())
    assert "peers" in data, "peers key missing"
    assert all(p["id"] != pid for p in data["peers"]), "peer still in file"
    print("delete_peer persists OK")


if __name__ == "__main__":
    test_delete_peer_persists()
    print("All unit tests passed")
