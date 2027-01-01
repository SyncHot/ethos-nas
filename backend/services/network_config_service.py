"""Network configuration service for systemd-networkd (EthOS OS image).

Provides read/write of IPv4/DNS/gateway/MTU per interface via the
deploy/ethos-network root helper, with validation and auto-rollback
support.

The helper is invoked with JSON on stdin, no arguments. All mutations are
serialised with a thread lock and a pending-confirm timer is managed here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.network_config_service")

_PENDING_STORE_NAME = "network_config_pending.json"
_MUTATION_LOCK = threading.Lock()
_PENDING_DATA: dict[str, Any] = {}
_PENDING_TASK: Optional[asyncio.Task] = None
_ROLLBACK_SECONDS = 30  # T seconds without confirmation -> rollback


class NetworkConfigError(RuntimeError):
    """Base class for config errors mapped to HTTP responses."""


class NetworkConfigValidationError(NetworkConfigError):
    """Invalid input (HTTP 400)."""


class NetworkConfigConflict(NetworkConfigError):
    """State conflict / busy mutation (HTTP 409)."""


class NetworkConfigUnavailable(NetworkConfigError):
    """Helper/systemd-networkd unavailable (HTTP 503)."""


class NetworkConfigTimeout(NetworkConfigError):
    """Helper timeout (HTTP 504)."""


def _now_ts() -> float:
    return time.time()


def _pending_store():
    return json_store.get(
        settings.DATA_DIR / _PENDING_STORE_NAME,
        lambda: {},
        version=1,
    )


def _load_pending() -> dict[str, Any]:
    try:
        data = _pending_store().load()
    except Exception:
        logger.warning("network_config: pending store unreadable", exc_info=True)
        data = {}
    if not isinstance(data, dict):
        return {}
    return data


def _save_pending(data: dict[str, Any]) -> None:
    try:
        _pending_store().save(data)
    except Exception:
        logger.error("network_config: could not save pending state", exc_info=True)


def reset_state() -> None:
    global _PENDING_DATA, _PENDING_TASK
    _PENDING_DATA.clear()
    _PENDING_TASK = None


def _helper_command() -> list[str]:
    if settings.NETWORK_VIA_SUDO:
        return ["sudo", "-n", settings.NETWORK_HELPER]
    return [settings.NETWORK_HELPER]


def _call_helper(request: dict, *, timeout: int | None = None) -> dict:
    budget = timeout or settings.NETWORK_HELPER_TIMEOUT
    try:
        result = subprocess.run(
            _helper_command(),
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=budget,
        )
    except subprocess.TimeoutExpired:
        raise NetworkConfigTimeout("Network helper timed out") from None
    except FileNotFoundError:
        raise NetworkConfigUnavailable("Network helper unavailable") from None
    except OSError as exc:
        raise NetworkConfigUnavailable("Network helper could not run") from exc

    try:
        response = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        response = {}

    if isinstance(response, dict) and response.get("ok") is False:
        code = str(response.get("error_code") or "error")
        detail = str(response.get("detail") or "Network operation failed")
        if code == "invalid_input":
            raise NetworkConfigValidationError(detail)
        if code == "unavailable":
            raise NetworkConfigUnavailable(detail)
        if code in ("busy", "conflict"):
            raise NetworkConfigConflict(detail)
        # Map other errors to generic unavailable
        raise NetworkConfigUnavailable(detail)

    return response


def _validate_interface_name(name: str) -> str:
    import re

    if not isinstance(name, str) or not name:
        raise NetworkConfigValidationError("Interface name must be non-empty")
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", name):
        raise NetworkConfigValidationError("Interface name contains invalid characters")
    return name


def _validate_ip_cidr(value: str) -> str:
    import ipaddress

    try:
        ipaddress.IPv4Network(value, strict=False)
    except Exception:
        raise NetworkConfigValidationError(f"Invalid IPv4 CIDR: {value}")
    return value


def _validate_mtu(value: int) -> int:
    if not isinstance(value, int):
        raise NetworkConfigValidationError("MTU must be integer")
    if value < 576 or value > 9000:
        raise NetworkConfigValidationError("MTU must be between 576 and 9000")
    return value


def _validate_dns_list(dns: list) -> list[str]:
    import ipaddress

    if not isinstance(dns, list):
        raise NetworkConfigValidationError("DNS must be a list")
    if len(dns) > 3:
        raise NetworkConfigValidationError("DNS list may contain at most 3 servers")
    out = []
    for item in dns:
        if not isinstance(item, str):
            raise NetworkConfigValidationError("DNS entries must be strings")
        try:
            ipaddress.IPv4Address(item)
        except Exception:
            raise NetworkConfigValidationError(f"Invalid DNS IPv4 address: {item}")
        out.append(item)
    return out


def _validate_config(interface: str, config: dict) -> dict[str, Any]:
    interface = _validate_interface_name(interface)
    if not isinstance(config, dict):
        raise NetworkConfigValidationError("config must be a dict")
    dhcp = config.get("dhcp", "auto")
    if dhcp not in ("auto", "static"):
        raise NetworkConfigValidationError("dhcp must be 'auto' or 'static'")
    out: dict[str, Any] = {"dhcp": dhcp}
    if dhcp == "static":
        address = config.get("address")
        if not address:
            raise NetworkConfigValidationError("address required for static config")
        _validate_ip_cidr(address)
        gateway = config.get("gateway")
        if not gateway:
            raise NetworkConfigValidationError("gateway required for static config")
        import ipaddress

        net = ipaddress.IPv4Network(address, strict=False)
        try:
            gw_ip = ipaddress.IPv4Address(gateway)
        except Exception:
            raise NetworkConfigValidationError("Invalid gateway IPv4 address")
        if gw_ip not in net:
            raise NetworkConfigValidationError("Gateway not in subnet")
        out["address"] = address
        out["gateway"] = gateway
        dns = config.get("dns", [])
        out["dns"] = _validate_dns_list(dns)
        mtu = config.get("mtu")
        if mtu is not None:
            out["mtu"] = _validate_mtu(int(mtu))
    return out


@dataclass
class PendingChange:
    interface: str
    config: dict
    timestamp: float = field(default_factory=_now_ts)
    confirmed: bool = False


def _get_pending_for_interface(interface: str) -> Optional[PendingChange]:
    data = _load_pending()
    entry = data.get(interface)
    if not entry:
        return None
    return PendingChange(
        interface=interface,
        config=entry.get("config", {}),
        timestamp=entry.get("timestamp", 0),
        confirmed=entry.get("confirmed", False),
    )


def _set_pending(interface: str, change: PendingChange) -> None:
    data = _load_pending()
    data[interface] = {
        "config": change.config,
        "timestamp": change.timestamp,
        "confirmed": change.confirmed,
    }
    _save_pending(data)


def _clear_pending(interface: str) -> None:
    data = _load_pending()
    if interface in data:
        del data[interface]
        _save_pending(data)


async def _schedule_rollback(interface: str):
    """Wait ROLLBACK_SECONDS and rollback if not confirmed."""
    await asyncio.sleep(_ROLLBACK_SECONDS)
    # Check if still pending and not confirmed
    pending = _get_pending_for_interface(interface)
    if pending and not pending.confirmed:
        logger.info("network_config: auto-rollback triggered for %s", interface)
        # Rollback by restoring previous config? For now, just clear pending
        # and reconfigure to DHCP (safe fallback). Helper does not support rollback directly,
        # so we call set_interface_config with dhcp auto.
        try:
            await asyncio.to_thread(
                _call_helper,
                {
                    "action": "set_interface_config",
                    "interface": interface,
                    "config": {"dhcp": "auto"},
                },
            )
        except Exception:
            logger.error("network_config: rollback failed for %s", interface, exc_info=True)
        _clear_pending(interface)


async def get_interface_config(interface: str) -> dict:
    interface = _validate_interface_name(interface)
    resp = await asyncio.to_thread(
        _call_helper,
        {
            "action": "get_interface_config",
            "interface": interface,
        },
    )
    if not resp.get("ok"):
        # Helper may return available:false
        if resp.get("available") is False:
            raise NetworkConfigUnavailable(resp.get("reason", "Networkd unavailable"))
        raise NetworkConfigUnavailable("Could not read interface config")
    config = resp.get("config", {})
    pending = _get_pending_for_interface(interface)
    return {
        "interface": interface,
        "available": True,
        "config": config,
        "pending_confirm": bool(pending and not pending.confirmed),
    }


async def set_interface_config(interface: str, config: dict) -> dict:
    interface = _validate_interface_name(interface)
    validated = _validate_config(interface, config)
    # Serialize mutations
    with _MUTATION_LOCK:
        # Check existing pending
        pending = _get_pending_for_interface(interface)
        if pending and not pending.confirmed:
            raise NetworkConfigConflict("A pending configuration change exists for this interface")
        # Call helper
        resp = await asyncio.to_thread(
            _call_helper,
            {
                "action": "set_interface_config",
                "interface": interface,
                "config": validated,
            },
        )
    if not resp.get("ok"):
        raise NetworkConfigUnavailable("Helper rejected config change")
    # Store pending
    change = PendingChange(interface=interface, config=validated)
    _set_pending(interface, change)
    # Schedule rollback
    global _PENDING_TASK
    if _PENDING_TASK and not _PENDING_TASK.done():
        _PENDING_TASK.cancel()
    _PENDING_TASK = asyncio.create_task(_schedule_rollback(interface))
    return {
        "interface": interface,
        "available": True,
        "config": validated,
        "pending_confirm": True,
    }


async def confirm_interface_config() -> dict:
    # Confirm all pending changes? For simplicity, confirm first pending.
    data = _load_pending()
    if not data:
        return {"ok": True, "confirmed": False}
    # Find first unconfirmed
    for interface, entry in list(data.items()):
        if not entry.get("confirmed", False):
            # Mark confirmed
            entry["confirmed"] = True
            _save_pending({interface: entry})
            # Cancel rollback task
            global _PENDING_TASK
            if _PENDING_TASK and not _PENDING_TASK.done():
                _PENDING_TASK.cancel()
                _PENDING_TASK = None
            # Call helper confirm
            await asyncio.to_thread(_call_helper, {"action": "confirm_interface_config"})
            return {"ok": True, "confirmed": True, "interface": interface}
    return {"ok": True, "confirmed": False}
