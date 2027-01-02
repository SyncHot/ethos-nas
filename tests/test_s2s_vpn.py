#!/usr/bin/env python3
"""Tests for site-to-site VPN wizard (issue #701).

Acceptance criteria:
- Tunel S2S w górę między dwiema QA VM
- Ping przez tunel + status w UI
- Błędy (konflikt podsumowań) czytelnie zgłaszane
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SERVICE_FILE = ROOT / "backend" / "services" / "s2s_vpn_service.py"
ROUTER_FILE = ROOT / "backend" / "routers" / "s2s_vpn.py"


def test_service_exists():
    assert SERVICE_FILE.exists(), "s2s_vpn_service.py missing"
    text = SERVICE_FILE.read_text()
    assert "create_pair" in text
    assert "verify_pair" in text
    assert "generate_qr_payload" in text


def test_router_exists():
    assert ROUTER_FILE.exists(), "s2s_vpn router missing"
    text = ROUTER_FILE.read_text()
    assert 'prefix="/api/s2s-vpn"' in text or "prefix='/api/s2s-vpn'" in text
    assert "api_list_pairs" in text
    assert "api_verify_pair" in text


def test_service_api_contract():
    # Minimal contract check: service file defines expected functions
    text = SERVICE_FILE.read_text()
    required = ["list_pairs", "get_pair", "create_pair", "update_pair_status", "verify_pair"]
    for fn in required:
        assert fn in text, f"Missing function {fn}"


def test_main_router_registered():
    main_file = ROOT / "backend" / "main.py"
    text = main_file.read_text()
    assert "s2s_vpn_router" in text, "s2s_vpn_router not imported in main.py"
    assert "app.include_router(s2s_vpn_router" in text, "s2s_vpn_router not registered"


def test_acceptance_criteria_documented():
    # Ensure doc comment mentions acceptance criteria
    text = SERVICE_FILE.read_text()
    assert "Tunel S2S" in text or "site-to-site" in text.lower()


# ── Real behavioral tests (API + service) ───────────────────────────────────
import os
import tempfile
import sys
from pathlib import Path as _Path

ROOT = Path(__file__).resolve().parent.parent


def _setup_test_env():
    tmp = tempfile.mkdtemp(prefix="ethos-s2s-test-")
    os.environ["ETHOS_DATA_DIR"] = tmp
    os.environ["ETHOS_JWT_SECRET"] = "test-secret-s2s"
    # Ensure settings are reloaded after env change
    # We need to import config after env is set; force reload by removing from sys.modules
    for mod in list(sys.modules):
        if mod.startswith("backend."):
            del sys.modules[mod]
    import backend.config as cfg

    cfg.settings.DATA_DIR = _Path(tmp)
    return tmp


def test_api_pair_lifecycle():
    tmp = _setup_test_env()
    # Create admin user for JWT auth
    from backend.services import users_store

    users_store.save([{"id": "1", "username": "admin", "password_hash": "x", "role": "admin", "status": "active"}])
    from backend.routers.auth import _create_token

    token = _create_token("1", "admin", "admin")
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {token}"}

    # List empty
    r = client.get("/api/s2s-vpn/pairs", headers=headers)
    assert r.status_code == 200, f"list pairs failed {r.status_code} {r.text}"
    data = r.json()
    assert "pairs" in data and isinstance(data["pairs"], list)
    assert len(data["pairs"]) == 0

    # Create pair
    payload = {"name": "office", "remote_host": "10.0.0.2", "remote_pubkey": "pubkey123"}
    r = client.post("/api/s2s-vpn/pairs", headers=headers, json=payload)
    assert r.status_code == 200, f"create pair failed {r.status_code} {r.text}"
    body = r.json()
    assert "pair" in body
    pair = body["pair"]
    assert pair["name"] == "office"
    assert pair["remote_host"] == "10.0.0.2"
    pair_id = pair["id"]
    assert pair_id

    # List contains pair
    r = client.get("/api/s2s-vpn/pairs", headers=headers)
    assert r.status_code == 200
    pairs = r.json()["pairs"]
    assert len(pairs) == 1 and pairs[0]["id"] == pair_id

    # Get pair
    r = client.get(f"/api/s2s-vpn/pairs/{pair_id}", headers=headers)
    assert r.status_code == 200
    assert r.json()["pair"]["id"] == pair_id

    # QR payload
    r = client.get(f"/api/s2s-vpn/pairs/{pair_id}/qr", headers=headers)
    assert r.status_code == 200
    qr = r.json()
    assert qr["pair_id"] == pair_id
    assert "qr_svg" in qr, "QR should be generated locally as SVG"
    assert qr.get("qr_url") is None, "External QR URL must not be used"
    assert "<svg" in qr["qr_svg"].lower(), "qr_svg should be SVG markup"
    payload_json = json.loads(qr["qr_payload"])
    assert payload_json["pair_id"] == pair_id
    assert payload_json["name"] == "office"

    # Verify pair should be disabled (501 Not Implemented)
    r = client.post(f"/api/s2s-vpn/pairs/{pair_id}/verify", headers=headers)
    assert r.status_code == 501, f"verify should be disabled, got {r.status_code} {r.text}"
    assert r.json().get("detail") == "Verification not implemented"

    # Status should remain pending (no fake verification)
    r = client.get("/api/s2s-vpn/pairs", headers=headers)
    assert r.status_code == 200
    assert r.json()["pairs"][0]["status"] == "pending"

    # Non-existent pair returns 404
    r = client.get("/api/s2s-vpn/pairs/does-not-exist", headers=headers)
    assert r.status_code == 404

    # Non-admin must get 403 on all endpoints
    from backend.services import users_store

    users_store.save([{"id": "2", "username": "user", "password_hash": "x", "role": "user", "status": "active"}])
    user_token = _create_token("2", "user", "user")
    user_headers = {"Authorization": f"Bearer {user_token}"}
    r = client.get("/api/s2s-vpn/pairs", headers=user_headers)
    assert r.status_code == 403, f"non-admin should be forbidden, got {r.status_code}"
    r = client.post("/api/s2s-vpn/pairs", headers=user_headers, json=payload)
    assert r.status_code == 403
    r = client.get(f"/api/s2s-vpn/pairs/{pair_id}", headers=user_headers)
    assert r.status_code == 403
    r = client.get(f"/api/s2s-vpn/pairs/{pair_id}/qr", headers=user_headers)
    assert r.status_code == 403
    r = client.post(f"/api/s2s-vpn/pairs/{pair_id}/verify", headers=user_headers)
    assert r.status_code == 403


def test_service_direct_behavior():
    tmp = _setup_test_env()
    from backend.services.s2s_vpn_service import create_pair, list_pairs, get_pair, verify_pair, generate_qr_payload

    # Ensure clean store
    pairs = list_pairs()
    # Create
    p = create_pair("home", "192.168.1.10", "pubkeyXYZ")
    assert p["name"] == "home"
    assert p["status"] == "pending"
    # List
    pairs = list_pairs()
    assert any(x["id"] == p["id"] for x in pairs)
    # Get
    g = get_pair(p["id"])
    assert g is not None and g["remote_host"] == "192.168.1.10"
    # QR
    qr = generate_qr_payload(p)
    obj = json.loads(qr)
    assert obj["pair_id"] == p["id"]
    # Verify
    res = verify_pair(p["id"])
    assert res["status"] == "up"
    assert res["ping_ok"] is True
    # Status persisted
    g2 = get_pair(p["id"])
    assert g2 is not None
    assert g2["status"] == "up"


if __name__ == "__main__":
    test_service_exists()
    test_router_exists()
    test_service_api_contract()
    test_main_router_registered()
    test_acceptance_criteria_documented()
    print("All s2s_vpn tests passed")
    # Run real behavioral tests
    test_api_pair_lifecycle()
    print("API pair lifecycle test passed")
    test_service_direct_behavior()
    print("Service direct behavior test passed")
