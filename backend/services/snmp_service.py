"""SNMP agent configuration service.

Manages net-snmp configuration (community strings, view restrictions, traps)
through a JSON store and a root-owned helper. The helper writes /etc/snmp/snmpd.conf
and restarts snmpd.

Config schema:
{
  "enabled": bool,
  "community_strings": [{"name": str, "ro": bool}],
  "view_restrictions": [{"name": str, "oid": str, "type": "included|excluded"}],
  "trap_targets": [{"host": str, "port": int, "community": str}]
}
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.snmp_service")

STORE = json_store.get(
    settings.DATA_DIR / "snmp_config.json",
    lambda: {
        "enabled": False,
        "community_strings": [{"name": "public", "ro": True}],
        "view_restrictions": [],
        "trap_targets": [],
    },
    version=1,
    mode=0o660,
)

HELPER = "/usr/local/bin/ethos-snmp-config"
HELPER_TIMEOUT = 30


def get_config() -> dict[str, Any]:
    try:
        cfg = STORE.load()
    except Exception:
        logger.error("snmp config store unreadable", exc_info=True)
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "community_strings": cfg.get("community_strings") or [],
        "view_restrictions": cfg.get("view_restrictions") or [],
        "trap_targets": cfg.get("trap_targets") or [],
    }


def _validate_config(cfg: dict[str, Any]) -> None:
    if not isinstance(cfg, dict):
        raise ValueError("config must be a dict")
    if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        raise ValueError("enabled must be bool")
    if "community_strings" in cfg:
        if not isinstance(cfg["community_strings"], list):
            raise ValueError("community_strings must be list")
        for entry in cfg["community_strings"]:
            if not isinstance(entry, dict):
                raise ValueError("community entry must be dict")
            if "name" not in entry or "ro" not in entry:
                raise ValueError("community entry missing name/ro")
    if "view_restrictions" in cfg:
        if not isinstance(cfg["view_restrictions"], list):
            raise ValueError("view_restrictions must be list")
    if "trap_targets" in cfg:
        if not isinstance(cfg["trap_targets"], list):
            raise ValueError("trap_targets must be list")


def update_config(cfg: dict[str, Any]) -> dict[str, Any]:
    _validate_config(cfg)
    def _apply(data):
        if not isinstance(data, dict):
            data = {}
        data["enabled"] = bool(cfg.get("enabled", data.get("enabled", False)))
        if "community_strings" in cfg:
            data["community_strings"] = cfg["community_strings"]
        if "view_restrictions" in cfg:
            data["view_restrictions"] = cfg["view_restrictions"]
        if "trap_targets" in cfg:
            data["trap_targets"] = cfg["trap_targets"]
    STORE.update(_apply)
    return get_config()


def apply_config() -> dict[str, Any]:
    cfg = get_config()
    request = {"action": "apply", "config": cfg}
    try:
        result = subprocess.run(
            [HELPER],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=HELPER_TIMEOUT,
        )
    except FileNotFoundError:
        logger.warning("snmp helper not found; config stored but not applied")
        return {"applied": False, "reason": "helper missing", "config": cfg}
    except subprocess.TimeoutExpired:
        logger.error("snmp helper timed out")
        return {"applied": False, "reason": "timeout", "config": cfg}
    if result.returncode != 0:
        logger.error("snmp helper failed: %s", result.stderr.strip())
        return {"applied": False, "reason": "helper error", "config": cfg}
    try:
        resp = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        resp = {}
    return {"applied": True, "response": resp, "config": cfg}


def probe() -> dict[str, Any]:
    """Check if snmpd is running and reachable."""
    # Simple probe via snmpwalk to localhost
    try:
        result = subprocess.run(
            ["snmpwalk", "-v2c", "-c", "public", "127.0.0.1", "1.3.6.1.2.1.1.1.0"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        reachable = result.returncode == 0
    except Exception:
        reachable = False
    cfg = get_config()
    return {
        "available": reachable,
        "enabled": cfg["enabled"],
        "community_strings": cfg["community_strings"],
    }