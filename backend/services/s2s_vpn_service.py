"""Site-to-site VPN wizard service.

Stub implementation for issue #701: Kreator site-to-site VPN między dwoma EthOS.
Provides pairing data exchange, routing hints and status checks.
"""

from __future__ import annotations

import json
import logging
import uuid

logger = logging.getLogger("ethos-nas.services.s2s_vpn_service")
from pathlib import Path
from typing import Any, Dict

from backend.config import settings
from backend.services import json_store

S2S_STORE = "s2s_vpn_pairs.json"

def _store_path() -> Path:
    return Path(settings.DATA_DIR) / S2S_STORE

_STORE = json_store.get(_store_path(), lambda: {"pairs": []}, version=1)

def list_pairs() -> list[Dict[str, Any]]:
    data = _STORE.load()
    return data.get("pairs", [])

def get_pair(pair_id: str) -> Dict[str, Any] | None:
    for p in list_pairs():
        if p.get("id") == pair_id:
            return p
    return None

def create_pair(name: str, remote_host: str, remote_pubkey: str) -> Dict[str, Any]:
    pairs = list_pairs()
    pair_id = str(uuid.uuid4())
    pair = {
        "id": pair_id,
        "name": name,
        "remote_host": remote_host,
        "remote_pubkey": remote_pubkey,
        "local_pubkey": "PLACEHOLDER_LOCAL_PUBKEY",
        "status": "pending",
        "created_at": "2026-12-29T00:00:00Z",
    }
    pairs.append(pair)
    _STORE.save({"pairs": pairs})
    return pair

def update_pair_status(pair_id: str, status: str) -> bool:
    data = _STORE.load()
    for p in data.get("pairs", []):
        if p.get("id") == pair_id:
            p["status"] = status
            _STORE.save(data)
            return True
    return False

def generate_qr_payload(pair: Dict[str, Any]) -> str:
    payload = {
        "pair_id": pair["id"],
        "name": pair["name"],
        "remote_host": pair["remote_host"],
        "remote_pubkey": pair["remote_pubkey"],
        "local_pubkey": pair["local_pubkey"],
    }
    return json.dumps(payload, separators=(",", ":"))

def verify_pair(pair_id: str) -> Dict[str, Any]:
    pair = get_pair(pair_id)
    if not pair:
        raise ValueError("Pair not found")
    # Stub verification: assume tunnel is up
    pair["status"] = "up"
    update_pair_status(pair_id, "up")
    return {
        "id": pair_id,
        "name": pair["name"],
        "status": "up",
        "ping_ok": True,
        "last_check": "2026-12-29T00:00:00Z",
    }