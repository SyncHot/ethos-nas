"""EthOS NAS — Network Management Router

REST:
- GET  /api/network/interfaces       — list interfaces with stats
- GET  /api/network/status           — default gateway, DNS servers, default routes (read-only)
- GET  /api/network/stats/history    — throughput history from the background sampler
- GET  /api/network/connectivity     — LAN/Wi-Fi state + preferred uplink
- GET  /api/network/peers            — other EthOS servers on the LAN via mDNS (_ethos._tcp)
- GET  /api/network/wifi/networks    — nearby Wi-Fi networks (admin)
- POST /api/network/wifi/connect     — connect/save a Wi-Fi network (admin)
- POST /api/network/uplink           — choose LAN or saved Wi-Fi preference (admin)
"""

import asyncio
import json
import logging
import os
import socket
import subprocess
import time
from typing import NoReturn, Optional

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query  # type: ignore
from pydantic import BaseModel  # type: ignore

from backend.config import settings
from backend.routers.auth import require_admin
from backend.services import network_manager_service as netmgr
from backend.services import network_config_service as netcfg
from backend.services import network_qos_service as qos
from backend.services.net_utils import classify_interface

logger = logging.getLogger("ethos-nas.routers.network")
router = APIRouter()

RESOLV_CONF = "/etc/resolv.conf"


def _fmt_bytes(b: int) -> str:
    """Format bytes to human-readable string."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b //= 1024
    return f"{b} PB"


def _get_interfaces() -> list[dict]:
    """Collect network interfaces with addresses and I/O stats."""
    addrs = psutil.net_if_addrs()
    stats = psutil.net_if_stats()
    io = psutil.net_io_counters(pernic=True)

    interfaces = []
    for name, addr_list in addrs.items():
        ipv4 = next((a.address for a in addr_list if a.family == socket.AF_INET), None)
        mac = next(
            (a.address for a in addr_list if a.family == psutil.AF_LINK),
            None,  # type: ignore[attr-defined]
        )
        stat = stats.get(name)
        nic_io = io.get(name)
        classification = classify_interface(name)
        interfaces.append(
            {
                "name": name,
                "status": "up" if (stat and stat.isup) else "down",
                "speed_mbps": stat.speed if stat else 0,
                "ipv4": ipv4 or "",
                "mac": mac or "",
                "bytes_sent": nic_io.bytes_sent if nic_io else 0,
                "bytes_recv": nic_io.bytes_recv if nic_io else 0,
                "bytes_sent_human": _fmt_bytes(nic_io.bytes_sent) if nic_io else "0 B",
                "bytes_recv_human": _fmt_bytes(nic_io.bytes_recv) if nic_io else "0 B",
                "packets_sent": nic_io.packets_sent if nic_io else 0,
                "packets_recv": nic_io.packets_recv if nic_io else 0,
                "errors_in": nic_io.errin if nic_io else 0,
                "errors_out": nic_io.errout if nic_io else 0,
                "drops_in": nic_io.dropin if nic_io else 0,
                "drops_out": nic_io.dropout if nic_io else 0,
                "kind": classification["kind"],
                "virtual": classification["virtual"],
            }
        )

    # Sort: physical interfaces first, then by name (up/down preserved as secondary)
    def sort_key(i: dict):
        is_physical = 0 if i.get("kind") == "physical" else 1
        # Keep up-first within each group for usability
        status_rank = 0 if i.get("status") == "up" else 1
        return (is_physical, status_rank, i["name"])

    interfaces.sort(key=sort_key)
    return interfaces


@router.get("/interfaces")
async def get_interfaces() -> dict:
    """Return all network interfaces with IP, MAC, and I/O stats."""
    import asyncio

    interfaces = await asyncio.to_thread(_get_interfaces)
    return {"interfaces": interfaces, "total": len(interfaces)}


# ── Connection status (gateway / DNS / routes) ───────────────────────────────


def _parse_dns_servers(path: str | None = None) -> list[str]:
    """Parse nameserver lines (IPv4/IPv6) from a resolv.conf-style file.

    Path resolved per call so RESOLV_CONF is overridable (tests). Missing/
    unreadable file yields [] — never raises.
    """
    if path is None:
        path = RESOLV_CONF
    servers: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0] == "nameserver":
                    servers.append(parts[1].strip())
    except OSError as exc:
        logger.debug("resolv.conf unreadable: %s", exc)
    return servers


def _default_routes() -> tuple[list[dict], str | None]:
    """Parse ``ip -j route show default`` → (routes, note). Never raises.

    A missing default route is a valid state (isolated network) and yields
    ([], None); only lookup/parse failures produce a human-readable note.
    """
    try:
        result = subprocess.run(
            ["ip", "-j", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return [], "`ip` command not found — route info unavailable"
    except Exception as exc:  # noqa: BLE001 — status endpoint must stay resilient
        logger.debug("ip route error: %s", exc)
        return [], f"route lookup failed ({exc.__class__.__name__})"
    if result.returncode != 0:
        return [], "route lookup failed (non-zero exit)"
    try:
        raw = json.loads(result.stdout or "[]")
    except (json.JSONDecodeError, TypeError):
        return [], "could not parse route output"
    routes: list[dict] = []
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict):
            continue
        entry: dict = {"dst": r.get("dst", ""), "dev": r.get("dev", "")}
        if r.get("gateway"):
            entry["gateway"] = r["gateway"]
        if r.get("prefsrc"):
            entry["source_ip"] = r["prefsrc"]
        routes.append(entry)
    return routes, None


def _collect_status() -> dict:
    """Assemble the connection status snapshot (pure reads)."""
    routes, note = _default_routes()
    gateway = None
    for r in routes:  # `ip` lists lowest-metric first — first gateway wins
        if r.get("gateway"):
            gateway = {"ip": r["gateway"], "interface": r.get("dev", ""), "source_ip": r.get("source_ip", "")}
            break
    status: dict = {
        "gateway": gateway,
        "dns_servers": _parse_dns_servers(),
        "routes": routes,
    }
    if note:
        status["note"] = note
    return status


@router.get("/status")
async def get_status() -> dict:
    """Default gateway, DNS servers and default routes (read-only)."""
    import asyncio

    return await asyncio.to_thread(_collect_status)


@router.get("/stats/history")
async def stats_history(
    minutes: int = Query(default=60, ge=1, le=720),
) -> dict:
    """Throughput points {ts, rx_bps, tx_bps} for the last `minutes` minutes."""
    from backend.services import net_stats_service as nss

    samples = await asyncio.to_thread(nss.get_history, minutes)
    return {
        "samples": samples,
        "interval_seconds": settings.NET_STATS_INTERVAL,
        "now": int(time.time()),
    }


@router.get("/traffic/devices")
async def traffic_devices(
    minutes: int = Query(default=60, ge=1, le=10080),
) -> dict:
    """Top talkers per device (IP/MAC) aggregated over last `minutes`."""
    from backend.services import traffic_accounting_service as tas

    return await asyncio.to_thread(tas.get_history, minutes)


@router.get("/traffic/shares")
async def traffic_shares(
    minutes: int = Query(default=60, ge=1, le=10080),
) -> dict:
    """Per-share traffic counters (SMB/NFS) aggregated over last `minutes`."""
    from backend.services import traffic_accounting_service as tas

    data = await asyncio.to_thread(tas.get_history, minutes)
    return {"shares": data["shares"], "samples_count": data["samples_count"], "now": data["now"]}


# ── LAN / Wi-Fi selection (NetworkManager via root helper) ───────────────────


class WifiConnectBody(BaseModel):
    ssid: str
    password: str = ""
    security: str = "wpa-psk"
    model_config = {"extra": "forbid"}


class UplinkBody(BaseModel):
    mode: str
    ssid: str | None = None
    model_config = {"extra": "forbid"}


def _raise_network_error(exc: Exception) -> NoReturn:
    if isinstance(exc, netmgr.NetworkValidationError):
        status_code = 400
    elif isinstance(exc, netmgr.NetworkConflict):
        status_code = 409
    elif isinstance(exc, netmgr.NetworkUnavailable):
        status_code = 503
    elif isinstance(exc, netmgr.NetworkTimeout):
        status_code = 504
    elif isinstance(exc, netmgr.NetworkBadGateway):
        status_code = 502
    else:
        status_code = 502
    logger.error("network: %s", exc)
    raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@router.get("/connectivity")
async def get_connectivity() -> dict:
    """Current LAN/Wi-Fi state, active uplink and stored preference."""
    try:
        return await asyncio.to_thread(netmgr.get_connectivity)
    except netmgr.NetworkError as exc:
        _raise_network_error(exc)
    except Exception:  # noqa: BLE001 — map unexpected failures to a clear 502
        _raise_network_error(netmgr.NetworkBadGateway("Network status unavailable"))


@router.get("/peers")
async def get_peers(refresh: bool = Query(default=False)) -> dict:
    """Discover other EthOS servers on the local network via `_ethos._tcp` mDNS.

    Read-only for any authenticated user. avahi-browse is blocking, so it runs
    in a worker thread; the service caches results briefly and degrades to
    `{available: false, reason}` when avahi/D-Bus is missing.
    """
    from backend.services import peer_discovery_service

    return await asyncio.to_thread(peer_discovery_service.discover_peers, force=refresh)


@router.get("/wifi/networks", dependencies=[Depends(require_admin)])
async def wifi_networks(refresh: bool = Query(default=False)) -> dict:
    """Scan nearby Wi-Fi networks (cached 10 s, max 40, admin only)."""
    try:
        return await asyncio.to_thread(netmgr.scan_wifi, refresh)
    except netmgr.NetworkError as exc:
        _raise_network_error(exc)
    except Exception:  # noqa: BLE001
        _raise_network_error(netmgr.NetworkBadGateway("Wi-Fi scan failed"))


@router.post("/wifi/connect", dependencies=[Depends(require_admin)])
async def wifi_connect(body: WifiConnectBody) -> dict:
    """Save/connect a Wi-Fi network and make it preferred (LAN stays up)."""
    try:
        return await asyncio.to_thread(netmgr.connect_wifi, body.ssid, body.password, body.security)
    except netmgr.NetworkError as exc:
        _raise_network_error(exc)
    except Exception:  # noqa: BLE001
        _raise_network_error(netmgr.NetworkBadGateway("Wi-Fi connection failed"))


@router.post("/uplink", dependencies=[Depends(require_admin)])
async def set_uplink(body: UplinkBody) -> dict:
    """Prefer LAN (disconnect Wi-Fi) or return to a saved Wi-Fi network."""
    try:
        return await asyncio.to_thread(netmgr.set_preferred_uplink, body.mode, body.ssid)
    except netmgr.NetworkError as exc:
        _raise_network_error(exc)
    except Exception:  # noqa: BLE001
        _raise_network_error(netmgr.NetworkBadGateway("Could not change the preferred uplink"))


class BondCreateBody(BaseModel):
    name: str
    mode: str
    slaves: list[str]
    mtu: int | None = None
    model_config = {"extra": "forbid"}


class VlanCreateBody(BaseModel):
    name: str
    parent: str
    vid: int
    mtu: int | None = None
    model_config = {"extra": "forbid"}


class RouteCreateBody(BaseModel):
    route_id: str
    dst: str
    gateway: str
    dev: str
    model_config = {"extra": "forbid"}


from backend.services import network_advanced_service as adv


@router.get("/bonds")
async def get_bonds() -> dict:
    return {"bonds": await asyncio.to_thread(adv.list_bonds)}


@router.post("/bonds", dependencies=[Depends(require_admin)])
async def create_bond(body: BondCreateBody) -> dict:
    try:
        res = await asyncio.to_thread(adv.create_bond, body.name, body.mode, body.slaves, body.mtu)
        return {"ok": True, "bond": res}
    except adv.AdvancedNetworkError as exc:
        if "exists" in str(exc):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/bonds/{name}", dependencies=[Depends(require_admin)])
async def delete_bond(name: str) -> dict:
    try:
        await asyncio.to_thread(adv.delete_bond, name)
        return {"ok": True}
    except adv.AdvancedNetworkError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/vlans")
async def get_vlans() -> dict:
    return {"vlans": await asyncio.to_thread(adv.list_vlans)}


@router.post("/vlans", dependencies=[Depends(require_admin)])
async def create_vlan(body: VlanCreateBody) -> dict:
    try:
        res = await asyncio.to_thread(adv.create_vlan, body.name, body.parent, body.vid, body.mtu)
        return {"ok": True, "vlan": res}
    except adv.AdvancedNetworkError as exc:
        if "exists" in str(exc):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/vlans/{name}", dependencies=[Depends(require_admin)])
async def delete_vlan(name: str) -> dict:
    try:
        await asyncio.to_thread(adv.delete_vlan, name)
        return {"ok": True}
    except adv.AdvancedNetworkError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/routes")
async def get_routes() -> dict:
    return {"routes": await asyncio.to_thread(adv.list_routes)}


@router.post("/routes", dependencies=[Depends(require_admin)])
async def add_route(body: RouteCreateBody) -> dict:
    try:
        res = await asyncio.to_thread(adv.add_route, body.route_id, body.dst, body.gateway, body.dev)
        return {"ok": True, "route": res}
    except adv.AdvancedNetworkError as exc:
        if "exists" in str(exc):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/routes/{route_id}", dependencies=[Depends(require_admin)])
async def delete_route(route_id: str) -> dict:
    try:
        await asyncio.to_thread(adv.delete_route, route_id)
        return {"ok": True}
    except adv.AdvancedNetworkError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


class InterfaceConfigBody(BaseModel):
    dhcp: str
    address: Optional[str] = None
    gateway: Optional[str] = None
    dns: Optional[list[str]] = None
    mtu: Optional[int] = None
    model_config = {"extra": "forbid"}


@router.get("/interfaces/{name}/config")
async def get_interface_config(name: str) -> dict:
    try:
        return await netcfg.get_interface_config(name)
    except netcfg.NetworkConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except netcfg.NetworkConfigUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.put("/interfaces/{name}/config", dependencies=[Depends(require_admin)])
async def put_interface_config(name: str, body: InterfaceConfigBody) -> dict:
    try:
        cfg = body.model_dump(exclude_none=True)
        return await netcfg.set_interface_config(name, cfg)
    except netcfg.NetworkConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except netcfg.NetworkConfigConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except netcfg.NetworkConfigUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/config/confirm", dependencies=[Depends(require_admin)])
async def confirm_interface_config() -> dict:
    try:
        return await netcfg.confirm_interface_config()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class QoSBody(BaseModel):
    rate_mbit: int
    model_config = {"extra": "forbid"}


@router.get("/qos")
async def get_qos() -> dict:
    try:
        limits = await asyncio.to_thread(qos.list_limits)
        return {"interfaces": limits}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.put("/qos/{iface}", dependencies=[Depends(require_admin)])
async def put_qos(iface: str, body: QoSBody) -> dict:
    try:
        result = await asyncio.to_thread(qos.set_limit, iface, body.rate_mbit)
        return result
    except qos.QoSValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except qos.QoSUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.delete("/qos/{iface}", dependencies=[Depends(require_admin)])
async def delete_qos(iface: str) -> dict:
    try:
        result = await asyncio.to_thread(qos.delete_limit, iface)
        return result
    except qos.QoSValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except qos.QoSUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
