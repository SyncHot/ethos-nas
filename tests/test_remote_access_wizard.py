"""Tests for remote access wizard aggregator."""

import pytest
from backend.services.remote_access_service import (
    get_status, refresh_status, readiness_check, run_final_test, set_wizard_option, _STORE
)

def test_default_store():
    status = get_status()
    assert status["ddns_enabled"] is False

def test_set_option():
    set_wizard_option("wireguard")
    wizard = _STORE.load()["wizard"]
    assert wizard["selected_option"] == "wireguard"

def test_readiness_check():
    rc = readiness_check("wireguard")
    assert rc["option"] == "wireguard"
    assert "items" in rc

def test_refresh_status():
    status = refresh_status()
    assert "ddns_enabled" in status
    assert "port_open" in status

def test_run_final_test():
    result = run_final_test()
    assert "ok" in result
    assert "status" in result
    assert result["option"] in ("wireguard", "tailscale", "relay")