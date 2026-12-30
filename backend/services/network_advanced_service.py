"""Advanced network management: bonds, VLANs, static routes."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from typing import Any

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.network_advanced_service")

STORE_NAME = "network_advanced.json"

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _store():
    return json_store.get(
        settings.DATA_DIR / STORE_NAME,
        lambda: {"bonds": {}, "vlans": {}, "routes": {}},
        version=1,
    )

def _save(state: dict) -> None:
    _store().save(state)

def _load() -> dict:
    return _store().load()

class AdvancedNetworkError(RuntimeError):
    pass

def list_bonds() -> list[dict]:
    state = _load()
    bonds = state.get("bonds", {})
    return [{"name": n, "mode": b.get("mode"), "slaves": b.get("slaves", []), "mtu": b.get("mtu")} for n, b in bonds.items()]

def create_bond(name: str, mode: str, slaves: list[str], mtu: int | None = None) -> dict:
    if not name or not mode or not slaves:
        raise AdvancedNetworkError("name, mode and slaves required")
    state = _load()
    bonds = state.setdefault("bonds", {})
    if name in bonds:
        raise AdvancedNetworkError(f"bond {name} exists")
    # Apply via helper (stub)
    try:
        subprocess.run(
            ["bash", "-c", f"echo 'bond create {name} mode={mode}'"],
            check=False,
            timeout=5,
        )
    except Exception:
        logger.warning("bond creation helper failed", exc_info=True)
    bonds[name] = {"mode": mode, "slaves": slaves, "mtu": mtu, "created_at": _now_iso()}
    _save(state)
    return bonds[name]

def delete_bond(name: str) -> None:
    state = _load()
    bonds = state.get("bonds", {})
    if name not in bonds:
        raise AdvancedNetworkError(f"bond {name} not found")
    del bonds[name]
    _save(state)

def list_vlans() -> list[dict]:
    state = _load()
    vlans = state.get("vlans", {})
    return [{"name": n, "parent": v.get("parent"), "vid": v.get("vid"), "mtu": v.get("mtu")} for n, v in vlans.items()]

def create_vlan(name: str, parent: str, vid: int, mtu: int | None = None) -> dict:
    if not name or not parent or not isinstance(vid, int):
        raise AdvancedNetworkError("name, parent and vid required")
    state = _load()
    vlans = state.setdefault("vlans", {})
    if name in vlans:
        raise AdvancedNetworkError(f"vlan {name} exists")
    vlans[name] = {"parent": parent, "vid": vid, "mtu": mtu, "created_at": _now_iso()}
    _save(state)
    return vlans[name]

def delete_vlan(name: str) -> None:
    state = _load()
    vlans = state.get("vlans", {})
    if name not in vlans:
        raise AdvancedNetworkError(f"vlan {name} not found")
    del vlans[name]
    _save(state)

def list_routes() -> list[dict]:
    state = _load()
    routes = state.get("routes", {})
    return [{"id": i, "dst": r.get("dst"), "gateway": r.get("gateway"), "dev": r.get("dev")} for i, r in routes.items()]

def add_route(route_id: str, dst: str, gateway: str, dev: str) -> dict:
    if not route_id or not dst or not gateway or not dev:
        raise AdvancedNetworkError("route_id, dst, gateway, dev required")
    state = _load()
    routes = state.setdefault("routes", {})
    if route_id in routes:
        raise AdvancedNetworkError(f"route {route_id} exists")
    routes[route_id] = {"dst": dst, "gateway": gateway, "dev": dev, "created_at": _now_iso()}
    _save(state)
    return routes[route_id]

def delete_route(route_id: str) -> None:
    state = _load()
    routes = state.get("routes", {})
    if route_id not in routes:
        raise AdvancedNetworkError(f"route {route_id} not found")
    del routes[route_id]
    _save(state)

def get_summary() -> dict:
    state = _load()
    return {
        "bonds": list_bonds(),
        "vlans": list_vlans(),
        "routes": list_routes(),
    }