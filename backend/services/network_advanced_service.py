"""Advanced network management: bonds, VLANs, static routes."""

from __future__ import annotations

import ipaddress
import logging
import re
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
    return [
        {"name": n, "mode": b.get("mode"), "slaves": b.get("slaves", []), "mtu": b.get("mtu")} for n, b in bonds.items()
    ]


NAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,15}$")
MODE_LIST = ["active-backup", "802.3ad", "balance-xor", "broadcast", "balance-tlb", "balance-alb", "balance-rr"]
MTU_MIN = 576
MTU_MAX = 9000
VID_MIN = 1
VID_MAX = 4094


def _validate_name(name: str, field: str = "name") -> None:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise AdvancedNetworkError(f"{field} must match ^[a-zA-Z0-9_.-]{{1,15}}$")


def _validate_mode(mode: str) -> None:
    if mode not in MODE_LIST:
        raise AdvancedNetworkError(f"mode must be one of {MODE_LIST}")


def _validate_mtu(mtu: int | None) -> None:
    if mtu is None:
        return
    if not isinstance(mtu, int) or not (MTU_MIN <= mtu <= MTU_MAX):
        raise AdvancedNetworkError(f"mtu must be between {MTU_MIN} and {MTU_MAX}")


def _validate_vid(vid: int) -> None:
    if not isinstance(vid, int) or not (VID_MIN <= vid <= VID_MAX):
        raise AdvancedNetworkError(f"vid must be between {VID_MIN} and {VID_MAX}")


def _validate_cidr(cidr: str) -> None:
    try:
        net = ipaddress.IPv4Network(cidr, strict=True)
    except Exception:
        raise AdvancedNetworkError(f"dst must be a valid IPv4 CIDR")


def _validate_ipv4(addr: str) -> None:
    try:
        ipaddress.IPv4Address(addr)
    except Exception:
        raise AdvancedNetworkError(f"gateway must be a valid IPv4 address")


def create_bond(name: str, mode: str, slaves: list[str], mtu: int | None = None) -> dict:
    _validate_name(name, "name")
    _validate_mode(mode)
    if not isinstance(slaves, list) or not slaves:
        raise AdvancedNetworkError("slaves required")
    for s in slaves:
        _validate_name(s, "slave name")
    _validate_mtu(mtu)
    store = _store()

    def mutator(state: dict) -> dict:
        bonds = state.setdefault("bonds", {})
        if name in bonds:
            raise AdvancedNetworkError(f"bond {name} exists")
        bonds[name] = {"mode": mode, "slaves": slaves, "mtu": mtu, "created_at": _now_iso()}
        return bonds[name]

    return store.update(mutator)


def delete_bond(name: str) -> None:
    _validate_name(name, "name")
    store = _store()

    def mutator(state: dict) -> None:
        bonds = state.get("bonds", {})
        if name not in bonds:
            raise AdvancedNetworkError(f"bond {name} not found")
        del bonds[name]

    store.update(mutator)


def list_vlans() -> list[dict]:
    state = _load()
    vlans = state.get("vlans", {})
    return [{"name": n, "parent": v.get("parent"), "vid": v.get("vid"), "mtu": v.get("mtu")} for n, v in vlans.items()]


def create_vlan(name: str, parent: str, vid: int, mtu: int | None = None) -> dict:
    _validate_name(name, "name")
    _validate_name(parent, "parent")
    _validate_vid(vid)
    _validate_mtu(mtu)
    store = _store()

    def mutator(state: dict) -> dict:
        vlans = state.setdefault("vlans", {})
        if name in vlans:
            raise AdvancedNetworkError(f"vlan {name} exists")
        vlans[name] = {"parent": parent, "vid": vid, "mtu": mtu, "created_at": _now_iso()}
        return vlans[name]

    return store.update(mutator)


def delete_vlan(name: str) -> None:
    _validate_name(name, "name")
    store = _store()

    def mutator(state: dict) -> None:
        vlans = state.get("vlans", {})
        if name not in vlans:
            raise AdvancedNetworkError(f"vlan {name} not found")
        del vlans[name]

    store.update(mutator)


def list_routes() -> list[dict]:
    state = _load()
    routes = state.get("routes", {})
    return [{"id": i, "dst": r.get("dst"), "gateway": r.get("gateway"), "dev": r.get("dev")} for i, r in routes.items()]


def add_route(route_id: str, dst: str, gateway: str, dev: str) -> dict:
    _validate_name(route_id, "route_id")
    _validate_cidr(dst)
    _validate_ipv4(gateway)
    _validate_name(dev, "dev")
    store = _store()

    def mutator(state: dict) -> dict:
        routes = state.setdefault("routes", {})
        if route_id in routes:
            raise AdvancedNetworkError(f"route {route_id} exists")
        routes[route_id] = {"dst": dst, "gateway": gateway, "dev": dev, "created_at": _now_iso()}
        return routes[route_id]

    return store.update(mutator)


def delete_route(route_id: str) -> None:
    _validate_name(route_id, "route_id")
    store = _store()

    def mutator(state: dict) -> None:
        routes = state.get("routes", {})
        if route_id not in routes:
            raise AdvancedNetworkError(f"route {route_id} not found")
        del routes[route_id]

    store.update(mutator)


def get_summary() -> dict:
    state = _load()
    return {
        "bonds": list_bonds(),
        "vlans": list_vlans(),
        "routes": list_routes(),
    }
