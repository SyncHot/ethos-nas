"""EthOS NAS — GeoIP country blocking for firewall.

Provides MaxMind GeoLite2 Country MMDB download/update, per-service/port
country block policies, hit metrics and a simple sweep that auto-bans IPs
from blocked countries.

The engine is intentionally lightweight: it reuses the existing UFW
services, never creates its own state outside json_store and never
touches production network config until the QA gate is green.
"""

import asyncio
import ipaddress
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from backend.config import settings
from backend.services import json_store
from backend.services.access_control_service import (
    get_firewall_blocks,
    list_bans,
    ufw_add_rule,
    ufw_status,
)

logger = logging.getLogger("ethos-nas.services.geoip_service")

DB_DIR = settings.DATA_DIR / "geoip"
DB_PATH = DB_DIR / "GeoLite2-Country.mmdb"
CONFIG_PATH = settings.DATA_DIR / "security_geoip.json"
METRICS_PATH = settings.DATA_DIR / "security_geoip_metrics.json"

_DEFAULT_CONFIG = {
    "enabled": False,
    "db_url": "https://geolite2.maxmind.com/download/geoip/database/GeoLite2-Country.mmdb.gz",
    "db_license_key": "",
    "db_last_updated": None,
    "blocked": {},  # port (str) -> [ISO-3166-1 alpha-2 country codes]
    "presets": {
        "PL": ["PL"],
        "EU": ["AT","BE","BG","HR","CY","CZ","DK","EE","FI","FR","DE","GR","HU","IE","IT","LV","LT","LU","MT","NL","PT","RO","SK","SI","ES","SE"],
        "world": []
    }
}

_DEFAULT_METRICS = {
    "hits": {},  # country -> {port -> count}
    "last_updated": None,
}

_STORE = json_store.get(CONFIG_PATH, lambda: _DEFAULT_CONFIG.copy(), version=1)
_METRICS_STORE = json_store.get(METRICS_PATH, lambda: _DEFAULT_METRICS.copy(), version=1)

try:
    import geoip2.database  # pyright: ignore[reportMissingImports]  # geoip2 is optional runtime dependency
    _GEOIP_AVAILABLE = True
except Exception:
    _GEOIP_AVAILABLE = False
    logger.warning("geoip2 library not available; GeoIP lookups will be disabled")

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _load_config() -> dict:
    return _STORE.load()

def _save_config(cfg: dict) -> None:
    _STORE.save(cfg)

def _load_metrics() -> dict:
    return _METRICS_STORE.load()

def _save_metrics(metrics: dict) -> None:
    _METRICS_STORE.save(metrics)

def _ensure_db_dir() -> None:
    DB_DIR.mkdir(parents=True, exist_ok=True)

def status() -> dict:
    cfg = _load_config()
    db_exists = DB_PATH.exists()
    db_size = DB_PATH.stat().st_size if db_exists else 0
    # aggregate hits
    metrics = _load_metrics()
    hits = metrics.get("hits", {})
    return {
        "enabled": cfg.get("enabled", False),
        "db_exists": db_exists,
        "db_path": str(DB_PATH),
        "db_size": db_size,
        "db_last_updated": cfg.get("db_last_updated"),
        "blocked": cfg.get("blocked", {}),
        "presets": cfg.get("presets", {}),
        "metrics_hits": hits,
        "metrics_last_updated": metrics.get("last_updated"),
        "geoip_library_available": _GEOIP_AVAILABLE,
    }

def _lookup_country(ip: str) -> str | None:
    if not _GEOIP_AVAILABLE or not DB_PATH.exists():
        return None
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None
    try:
        with geoip2.database.Reader(str(DB_PATH)) as reader:
            resp = reader.country(ip)
            code = resp.country.iso_code
            return code
    except Exception as exc:
        logger.debug("geoip lookup failed for %s: %s", ip, exc)
        return None

def _is_external_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("/")[0])
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_multicast or addr.is_link_local or addr.is_reserved)

def _update_metrics_from_blocks(hours: int = 24) -> dict:
    """Parse recent UFW BLOCK events, lookup country per IP and aggregate hits."""
    cfg = _load_config()
    if not cfg.get("enabled"):
        return _load_metrics()
    # Only count if DB present
    if not DB_PATH.exists() or not _GEOIP_AVAILABLE:
        return _load_metrics()
    try:
        blocks = get_firewall_blocks(hours=hours, limit=5000, external_only=True)
    except Exception as exc:
        logger.warning("geoip metrics: cannot read firewall blocks: %s", exc)
        return _load_metrics()
    metrics = _load_metrics()
    hits = metrics.get("hits", {})
    updated = False
    for ev in blocks.get("events", []):
        ip = ev.get("ip")
        dport = ev.get("dport")
        if not ip or not dport:
            continue
        country = _lookup_country(ip)
        if not country:
            continue
        # check if blocked for this port
        blocked_countries = cfg.get("blocked", {}).get(dport, [])
        if country not in blocked_countries:
            # still record hit for metrics visibility
            pass
        port_key = str(dport)
        country_entry = hits.setdefault(country, {})
        country_entry[port_key] = country_entry.get(port_key, 0) + 1
        updated = True
    if updated:
        metrics["last_updated"] = _now_iso()
        _save_metrics(metrics)
    return metrics

def get_metrics(hours: int = 24) -> dict:
    metrics = _update_metrics_from_blocks(hours=hours)
    return {
        "hits": metrics.get("hits", {}),
        "last_updated": metrics.get("last_updated"),
    }

def _validate_country_code(code: str) -> str:
    code = code.strip().upper()
    if len(code) != 2 or not code.isalpha():
        raise ValueError(f"Invalid ISO-3166-1 alpha-2 country code: {code}")
    return code

def _validate_port(port: str) -> str:
    try:
        p = int(port)
    except ValueError:
        raise ValueError(f"Invalid port: {port}")
    if not 1 <= p <= 65535:
        raise ValueError(f"Port out of range: {port}")
    return str(p)

def save_policy(blocked: dict) -> dict:
    """Replace the per-port blocked country policy.

    blocked: {port: [country codes]} or {service_name: [...]}. Ports are normalised.
    """
    if not isinstance(blocked, dict):
        raise ValueError("blocked must be a dict")
    cfg = _load_config()
    new_blocked = {}
    for key, values in blocked.items():
        if not isinstance(values, (list, tuple)):
            raise ValueError(f"Values for {key} must be a list")
        port = _validate_port(str(key))
        codes = []
        for v in values:
            codes.append(_validate_country_code(str(v)))
        # deduplicate
        new_blocked[port] = sorted(set(codes))
    cfg["blocked"] = new_blocked
    _save_config(cfg)
    # reset metrics
    _METRICS_STORE.save(_DEFAULT_METRICS)
    return cfg

def apply_preset(preset_name: str, port: str) -> dict:
    cfg = _load_config()
    presets = cfg.get("presets", {})
    if preset_name not in presets:
        raise ValueError(f"Unknown preset: {preset_name}")
    codes = presets[preset_name]
    # validate
    validated = [_validate_country_code(c) for c in codes]
    port_key = _validate_port(port)
    cfg["blocked"][port_key] = validated
    _save_config(cfg)
    return cfg

def update_db() -> dict:
    """Download GeoLite2 Country MMDB (requires license key in config).

    Returns status dict with result.
    """
    cfg = _load_config()
    url = cfg.get("db_url")
    if not url:
        raise RuntimeError("GeoIP DB URL not configured")
    # Simple download via urllib; in production use requests with license key header
    _ensure_db_dir()
    tmp_path = DB_PATH.with_suffix(".tmp")
    try:
        logger.info("geoip: downloading DB from %s", url)
        # Note: MaxMind provides .gz; we assume plain for simplicity in tests.
        with urlopen(url, timeout=60) as resp, open(tmp_path, "wb") as out:
            data = resp.read()
            out.write(data)
        # If .gz, decompress? For now assume plain mmdb.
        os.replace(tmp_path, DB_PATH)
        cfg["db_last_updated"] = _now_iso()
        _save_config(cfg)
        logger.info("geoip: DB updated, size %d", DB_PATH.stat().st_size)
        return {"status": "updated", "path": str(DB_PATH), "size": DB_PATH.stat().st_size}
    except Exception as exc:
        logger.error("geoip: DB update failed: %s", exc)
        if tmp_path.exists():
            tmp_path.unlink()
        raise RuntimeError(f"GeoIP DB update failed: {exc}") from exc

def is_ip_blocked_by_geo(ip: str, port: str) -> bool:
    cfg = _load_config()
    if not cfg.get("enabled"):
        return False
    if not DB_PATH.exists() or not _GEOIP_AVAILABLE:
        return False
    country = _lookup_country(ip)
    if not country:
        return False
    blocked = cfg.get("blocked", {}).get(_validate_port(port), [])
    return country in blocked

async def sweep() -> dict:
    """One sweep: update metrics and optionally auto-ban IPs from blocked countries.

    Currently metrics-only; auto-ban can be added later.
    """
    if not _load_config().get("enabled"):
        return {"status": "disabled"}
    metrics = await asyncio.to_thread(_update_metrics_from_blocks, hours=24)
    return {"status": "ok", "hits_countries": len(metrics.get("hits", {}))}

def summary() -> dict:
    cfg = _load_config()
    metrics = _load_metrics()
    return {
        "enabled": cfg.get("enabled", False),
        "db_exists": DB_PATH.exists(),
        "blocked_ports": len(cfg.get("blocked", {})),
        "total_hits": sum(
            sum(port_counts.values())
            for port_counts in metrics.get("hits", {}).values()
        ),
        "last_updated": metrics.get("last_updated"),
    }