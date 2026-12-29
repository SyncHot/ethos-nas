"""Tests for fleet service."""

import sys
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="ethos-fleet-test-")
os.environ["ETHOS_DATA_DIR"] = _tmp
os.environ.setdefault("ETHOS_TEST_PASSWORD", "x")
os.environ["ETHOS_JWT_SECRET"] = "fleet-test-secret"

import backend.config as config
config.settings.DATA_DIR = Path(_tmp)

from backend.services import fleet_service
from backend.services import peer_discovery_service

RESULTS = []

def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def test_node_id():
    node = {"hostname": "nas1", "address": "192.168.1.10"}
    nid = fleet_service._node_id(node)
    return nid == "nas1@192.168.1.10"

def test_make_node_from_peer():
    peer = {
        "hostname": "nas2",
        "address": "10.0.0.5",
        "port": 9000,
        "version": "1.2.3",
        "url": "http://10.0.0.5:9000",
        "self": False,
    }
    node = fleet_service._make_node_from_peer(peer)
    return (node["id"] == "nas2@10.0.0.5" and node["hostname"] == "nas2" and
            node["address"] == "10.0.0.5" and node["version"] == "1.2.3" and
            node["status"] == "up")

def test_merge_discovered():
    nodes = []
    discovered = [
        {"hostname": "a", "address": "1.1.1.1", "port": 9000, "version": "v1", "url": "", "self": False},
        {"hostname": "b", "address": "1.1.1.2", "port": 9000, "version": "v2", "url": "", "self": False},
    ]
    merged = fleet_service._merge_discovered(nodes, discovered)
    if len(merged) != 2:
        return False
    ids = {n["id"] for n in merged}
    return "a@1.1.1.1" in ids and "b@1.1.1.2" in ids

def test_refresh_fleet_nodes():
    peer_discovery_service.reset_cache()
    original = peer_discovery_service.discover_peers
    peer_discovery_service.discover_peers = lambda force=False: {"available": True, "peers": [], "scanned_at": 1234567890}
    try:
        result = fleet_service.refresh_fleet_nodes(force=True)
        return "nodes" in result and "drift" in result and result["drift"]["count"] >= 0
    finally:
        peer_discovery_service.discover_peers = original

def test_register_and_unregister():
    nid = "testhost@10.10.10.10"
    nodes = fleet_service._load_nodes()
    nodes = [n for n in nodes if n["id"] != nid]
    fleet_service._save_nodes(nodes)
    res = fleet_service.register_node("testhost", "10.10.10.10", 9000, "1.0")
    if not res.get("ok"):
        return False
    nodes = fleet_service._load_nodes()
    if not any(n["id"] == nid for n in nodes):
        return False
    res2 = fleet_service.unregister_node(nid)
    if not res2.get("ok"):
        return False
    nodes = fleet_service._load_nodes()
    return not any(n["id"] == nid for n in nodes)

if __name__ == "__main__":
    print("Fleet service tests")
    check("node_id", test_node_id())
    check("make_node_from_peer", test_make_node_from_peer())
    check("merge_discovered", test_merge_discovered())
    check("refresh_fleet_nodes", test_refresh_fleet_nodes())
    check("register_and_unregister", test_register_and_unregister())
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n{passed}/{total} tests passed")
    sys.exit(0 if passed == total else 1)