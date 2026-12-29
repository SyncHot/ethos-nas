"""EthOS fleet management — roll-up health and discovery for N nodes.

Maintains a persistent registry of fleet nodes (discovered via mDNS and manually
registered). Provides a read-only view for the Fleet dashboard, version drift
reporting, and missing-node alerts.

The store is JSON under settings.DATA_DIR / "fleet_nodes.json" (version 1). Nodes
are merged from peer discovery and manual entries; last_seen is updated on each
discovery cycle. A node is considered down when it has not been seen for
NODE_TIMEOUT_S seconds and is not a manual entry that was explicitly marked
offline.

Alerts are emitted via notifications_service.emit_event() when a node transitions
to down. Deduplication is handled by the notification system.
"""

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.config import settings
from backend.services import json_store
from backend.services import peer_discovery_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.fleet_service")

NODE_TIMEOUT_S = 300  # 5 minutes without a discovery heartbeat → down

_STORE = json_store.get(
    settings.DATA_DIR / "fleet_nodes.json",
    default_factory=lambda: {"version": 1, "nodes": []},
    version=1,
)

def _now_ts() -> float:
    return time.time()

def _node_id(node: Dict[str, Any]) -> str:
    # Stable identifier: hostname + address
    host = node.get("hostname") or node.get("name") or ""
    addr = node.get("address") or ""
    return f"{host.lower()}@{addr}"

def _make_node_from_peer(peer: Dict[str, Any], manual: bool = False) -> Dict[str, Any]:
    hostname = peer.get("hostname") or ""
    address = peer.get("address") or ""
    port = int(peer.get("port") or 9000)
    version = peer.get("version") or ""
    return {
        "id": _node_id({"hostname": hostname, "address": address}),
        "hostname": hostname,
        "address": address,
        "port": port,
        "url": peer.get("url") or f"http://{address}:{port}",
        "version": version,
        "last_seen": _now_ts(),
        "manual": manual,
        "status": "up",
        "self": bool(peer.get("self")),
    }

def _load_nodes() -> List[Dict[str, Any]]:
    data = _STORE.load()
    return data.get("nodes", [])

def _save_nodes(nodes: List[Dict[str, Any]]) -> None:
    data = {"version": 1, "nodes": nodes}
    _STORE.save(data)

def _merge_discovered(nodes: List[Dict[str, Any]], discovered: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # Build map by id
    node_map = {n["id"]: n for n in nodes}
    now = _now_ts()
    for peer in discovered:
        nid = _node_id(peer)
        existing = node_map.get(nid)
        if existing:
            existing["hostname"] = peer.get("hostname") or existing.get("hostname")
            existing["address"] = peer.get("address") or existing.get("address")
            existing["port"] = int(peer.get("port") or existing.get("port") or 9000)
            existing["url"] = peer.get("url") or existing.get("url")
            existing["version"] = peer.get("version") or existing.get("version") or ""
            existing["last_seen"] = now
            existing["status"] = "up"
            existing["self"] = bool(peer.get("self"))
        else:
            node = _make_node_from_peer(peer, manual=False)
            node_map[nid] = node
    # Update status for nodes not seen this cycle
    for nid, node in list(node_map.items()):
        if node.get("manual"):
            # Manual nodes keep their status unless explicitly refreshed
            continue
        if node.get("self"):
            # Self node is always up
            node["status"] = "up"
            node["last_seen"] = now
            continue
        last_seen = node.get("last_seen", 0)
        if now - last_seen > NODE_TIMEOUT_S:
            if node.get("status") != "down":
                node["status"] = "down"
                # Emit alert on transition
                emit_event(
                    kind="warning",
                    title="Fleet node unreachable",
                    message=f"Node {node['hostname']} ({node['address']}) has not responded for {int(now - last_seen)}s.",
                    source="fleet",
                    action=None,
                    dedupe_key=f"fleet_node_down:{nid}",
                )
                logger.warning("Fleet node down: %s", nid)
        else:
            node["status"] = "up"
    # Return list sorted by status then hostname
    ordered = sorted(node_map.values(), key=lambda n: (n.get("status") != "up", n.get("hostname") or ""))
    return ordered

def refresh_fleet_nodes(force: bool = False) -> Dict[str, Any]:
    """Refresh fleet registry from mDNS discovery and return roll-up summary."""
    # Discover peers (cached)
    discovery = peer_discovery_service.discover_peers(force=force)
    discovered = []
    if discovery.get("available"):
        discovered = discovery.get("peers", [])
    # Load existing nodes
    nodes = _load_nodes()
    # Merge
    merged = _merge_discovered(nodes, discovered)
    _save_nodes(merged)
    # Build version drift report
    versions = {}
    for n in merged:
        v = n.get("version") or ""
        versions.setdefault(v, []).append(n["hostname"] or n["id"])
    drift = {
        "count": len(merged),
        "up": sum(1 for n in merged if n.get("status") == "up"),
        "down": sum(1 for n in merged if n.get("status") == "down"),
        "versions": versions,
        "unique_versions": len(versions),
    }
    return {"nodes": merged, "drift": drift, "scanned_at": discovery.get("scanned_at") or _now_ts()}

def get_fleet_nodes() -> Dict[str, Any]:
    """Return current fleet nodes without forcing a fresh discovery."""
    nodes = _load_nodes()
    # Update status based on timeout
    now = _now_ts()
    for n in nodes:
        if n.get("manual"):
            continue
        if n.get("self"):
            n["status"] = "up"
            n["last_seen"] = now
            continue
        if now - n.get("last_seen", 0) > NODE_TIMEOUT_S:
            n["status"] = "down"
        else:
            n["status"] = "up"
    # Save status updates
    _save_nodes(nodes)
    versions = {}
    for n in nodes:
        v = n.get("version") or ""
        versions.setdefault(v, []).append(n["hostname"] or n["id"])
    drift = {
        "count": len(nodes),
        "up": sum(1 for n in nodes if n.get("status") == "up"),
        "down": sum(1 for n in nodes if n.get("status") == "down"),
        "versions": versions,
        "unique_versions": len(versions),
    }
    return {"nodes": nodes, "drift": drift}

def register_node(hostname: str, address: str, port: int = 9000, version: str = "") -> Dict[str, Any]:
    """Manually register a fleet node (admin only)."""
    nodes = _load_nodes()
    nid = f"{hostname.lower()}@{address}"
    existing = next((n for n in nodes if n["id"] == nid), None)
    if existing:
        existing["hostname"] = hostname
        existing["address"] = address
        existing["port"] = int(port)
        existing["url"] = f"http://{address}:{port}"
        existing["version"] = version or existing.get("version", "")
        existing["last_seen"] = _now_ts()
        existing["manual"] = True
        existing["status"] = "up"
    else:
        node = {
            "id": nid,
            "hostname": hostname,
            "address": address,
            "port": int(port),
            "url": f"http://{address}:{port}",
            "version": version,
            "last_seen": _now_ts(),
            "manual": True,
            "status": "up",
            "self": False,
        }
        nodes.append(node)
    _save_nodes(nodes)
    logger.info("Fleet node manually registered: %s", nid)
    return {"ok": True, "node_id": nid}

def unregister_node(node_id: str) -> Dict[str, Any]:
    nodes = _load_nodes()
    before = len(nodes)
    nodes = [n for n in nodes if n["id"] != node_id]
    if len(nodes) == before:
        return {"ok": False, "reason": "node not found"}
    _save_nodes(nodes)
    logger.info("Fleet node unregistered: %s", node_id)
    return {"ok": True}

def reset_cache() -> None:
    peer_discovery_service.reset_cache()