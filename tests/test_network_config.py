#!/usr/bin/env python3
"""Tests for network config service/API (systemd-networkd)."""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.config import settings
from backend.services import network_config_service as netcfg

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ethos-network-config-"))
    old_data_dir = settings.DATA_DIR
    settings.DATA_DIR = tmp
    netcfg.reset_state()

    # Mock helper call
    calls = []

    def fake_call(request, timeout=None):
        calls.append(dict(request))
        action = request.get("action")
        if action == "get_interface_config":
            return {
                "ok": True,
                "available": True,
                "backend": "systemd-networkd",
                "config": {
                    "interface": request.get("interface"),
                    "dhcp": "static",
                    "address": "192.168.1.10/24",
                    "gateway": "192.168.1.1",
                    "dns": ["1.1.1.1"],
                    "mtu": 1500,
                },
            }
        if action == "set_interface_config":
            return {"ok": True, "pending_confirm": True}
        if action == "confirm_interface_config":
            return {"ok": True, "confirmed": True}
        return {"ok": True}

    old_call = netcfg._call_helper
    netcfg._call_helper = fake_call

    try:
        # GET config
        import asyncio

        cfg = asyncio.run(netcfg.get_interface_config("eth0"))
        check("get_interface_config returns available", cfg.get("available") is True)
        check("get_interface_config returns pending_confirm False", cfg.get("pending_confirm") is False)
        check(
            "get_interface_config returns config with address",
            cfg.get("config", {}).get("address") == "192.168.1.10/24",
        )

        # PUT config validation
        try:
            asyncio.run(netcfg.set_interface_config("eth0", {"dhcp": "static", "address": "bad", "gateway": "1.1.1.1"}))
            check("set_interface_config rejects bad address", False)
        except netcfg.NetworkConfigValidationError:
            check("set_interface_config rejects bad address", True)

        # Successful set
        res = asyncio.run(
            netcfg.set_interface_config(
                "eth0",
                {"dhcp": "static", "address": "10.0.0.5/24", "gateway": "10.0.0.1", "dns": ["8.8.8.8"], "mtu": 1400},
            )
        )
        check("set_interface_config returns pending_confirm True", res.get("pending_confirm") is True)
        # Check pending state visible
        cfg2 = asyncio.run(netcfg.get_interface_config("eth0"))
        check("pending_confirm visible after set", cfg2.get("pending_confirm") is True)

        # Confirm
        conf = asyncio.run(netcfg.confirm_interface_config())
        check("confirm_interface_config returns confirmed", conf.get("ok") and conf.get("confirmed"))

        # After confirm, pending cleared
        cfg3 = asyncio.run(netcfg.get_interface_config("eth0"))
        check("pending_confirm cleared after confirm", cfg3.get("pending_confirm") is False)

        # Conflict when pending exists
        # Simulate pending by setting again without confirming? Actually confirm cleared.
        # Set again to create pending
        asyncio.run(netcfg.set_interface_config("eth0", {"dhcp": "auto"}))
        try:
            asyncio.run(netcfg.set_interface_config("eth0", {"dhcp": "auto"}))
            check("set_interface_config rejects concurrent mutation", False)
        except netcfg.NetworkConfigConflict:
            check("set_interface_config rejects concurrent mutation", True)

    finally:
        netcfg._call_helper = old_call
        settings.DATA_DIR = old_data_dir

    failed = [item for item in RESULTS if not item[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
