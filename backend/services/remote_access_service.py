"""Remote access wizard aggregator.

Aggregates DDNS, WireGuard package, Tailscale (stub) and port reachability
checks into a single wizard flow with readiness checks and final test.
Store: <DATA_DIR>/remote_access.json (json_store, v1)
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict

from backend.config import settings
from backend.services import json_store
from backend.services.ddns_service import get_status as ddns_get_status, public_config as ddns_public_config
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.remote_access_service")
DATA_FILE = settings.DATA_DIR / "remote_access.json"
SCHEMA_VERSION = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_store() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "wizard": {
            "selected_option": None,  # tailscale | wireguard | relay
            "steps": {},
            "last_test_at": None,
            "last_test_ok": False,
            "last_test_detail": "",
        },
        "status": {
            "ddns_enabled": False,
            "ddns_last_ip": "",
            "port_open": False,
            "port_last_check": None,
            "wireguard_installed": False,
            "tailscale_installed": False,
            "last_updated": None,
        },
    }


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=None)


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    return data


def get_status() -> dict:
    data = _STORE.load()
    return dict(data.get("status", {}))


def update_status(partial: dict) -> None:
    data = _STORE.load()
    status = data.setdefault("status", {})
    status.update(partial)
    status["last_updated"] = _now_iso()
    _STORE.save(data)


def get_wizard() -> dict:
    data = _STORE.load()
    return dict(data.get("wizard", {}))


def set_wizard_option(option: str) -> None:
    if option not in ("tailscale", "wireguard", "relay"):
        raise ValueError("Invalid remote access option")
    data = _STORE.load()
    wizard = data.setdefault("wizard", {})
    wizard["selected_option"] = option
    _STORE.save(data)
    logger.info("Remote access wizard option set to %s", option)


def _check_port_open(port: int = 51820, timeout: float = 3.0) -> bool:
    # Simple TCP reachability check to localhost? For external check we need public IP.
    # For now, just check if the port is listening locally (WireGuard).
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(("127.0.0.1", port))
        return True
    except Exception:
        return False


def refresh_status() -> dict:
    ddns_cfg = ddns_public_config()
    ddns_stat = ddns_get_status()
    status_updates = {
        "ddns_enabled": bool(ddns_cfg.get("enabled")),
        "ddns_last_ip": ddns_stat.get("last_ip", ""),
    }
    # Port check (WireGuard default)
    port_open = _check_port_open(51820)
    status_updates["port_open"] = port_open
    # Package installed checks (stub – read from package registry)
    # For now, assume WireGuard package installed if DDNS enabled or config exists
    status_updates["wireguard_installed"] = bool(ddns_cfg.get("enabled") or ddns_cfg.get("hostname"))
    status_updates["tailscale_installed"] = False
    update_status(status_updates)
    return get_status()


def readiness_check(option: str) -> dict:
    status = get_status()
    checks = {
        "option": option,
        "ready": False,
        "items": {},
    }
    if option == "wireguard":
        items = {
            "ddns_enabled": bool(status.get("ddns_enabled")),
            "port_open": bool(status.get("port_open")),
            "wireguard_installed": bool(status.get("wireguard_installed")),
        }
        checks["items"] = items
        checks["ready"] = all(items.values())
    elif option == "tailscale":
        items = {"tailscale_installed": bool(status.get("tailscale_installed"))}
        checks["items"] = items
        checks["ready"] = items["tailscale_installed"]
    else:
        checks["items"] = {}
        checks["ready"] = False
    return checks


def run_final_test() -> dict:
    # Refresh status first
    status = refresh_status()
    wizard = get_wizard()
    option = wizard.get("selected_option") or "wireguard"
    readiness = readiness_check(option)
    ok = bool(readiness.get("ready"))
    detail = "Remote access ready" if ok else "Remote access not ready – check DDNS and port"
    # Persist test result
    data = _STORE.load()
    w = data.setdefault("wizard", {})
    w["last_test_at"] = _now_iso()
    w["last_test_ok"] = ok
    w["last_test_detail"] = detail
    _STORE.save(data)
    logger.info("Remote access final test %s for option %s", "passed" if ok else "failed", option)
    emit_event(
        "success" if ok else "warning",
        "Remote access test",
        detail,
        source="remote_access",
        dedupe_key="remote-access-test",
    )
    return {
        "option": option,
        "ok": ok,
        "readiness": readiness,
        "status": status,
        "detail": detail,
    }


async def start_watcher():
    # Background refresh every 5 min
    while True:
        try:
            refresh_status()
        except Exception:
            logger.error("Remote access status refresh failed", exc_info=True)
        await asyncio.sleep(300)
