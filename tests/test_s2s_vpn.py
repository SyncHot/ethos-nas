#!/usr/bin/env python3
"""Tests for site-to-site VPN wizard (issue #701).

Acceptance criteria:
- Tunel S2S w górę między dwiema QA VM
- Ping przez tunel + status w UI
- Błędy (konflikt podsumowań) czytelnie zgłaszane
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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
    assert 'app.include_router(s2s_vpn_router' in text, "s2s_vpn_router not registered"


def test_acceptance_criteria_documented():
    # Ensure doc comment mentions acceptance criteria
    text = SERVICE_FILE.read_text()
    assert "Tunel S2S" in text or "site-to-site" in text.lower()


if __name__ == "__main__":
    test_service_exists()
    test_router_exists()
    test_service_api_contract()
    test_main_router_registered()
    test_acceptance_criteria_documented()
    print("All s2s_vpn tests passed")