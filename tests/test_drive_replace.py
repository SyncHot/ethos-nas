"""Tests for RAID drive replacement wizard (issue #661)."""

import json
import time
import base64
import hashlib
import hmac
from pathlib import Path

import pytest

from backend.services.raid_service import parse_mdstat, _is_degraded, remove_member, add_member
import backend.services.raid_service as rs


def test_parse_mdstat_degraded():
    mdstat = """
md0 : active raid1 sda2[0] sdb2[1](F)
  195310144 blocks [2/2] [U_]
"""
    arrays = parse_mdstat(mdstat)
    assert len(arrays) == 1
    arr = arrays[0]
    assert arr["name"] == "md0"
    assert arr["degraded"] is True
    assert arr["active_disks"] == 2
    assert arr["total_disks"] == 2


def test_is_degraded_flag():
    arr = {
        "state": "active",
        "members": [{"role": "faulty"}],
        "status_flags": "UU",
        "active_disks": 2,
        "total_disks": 2,
    }
    assert _is_degraded(arr) is True


def test_is_degraded_status_flags():
    arr = {
        "state": "active",
        "members": [{"role": "active"}],
        "status_flags": "U_",
        "active_disks": 1,
        "total_disks": 2,
    }
    assert _is_degraded(arr) is True


def test_remove_member_invokes_helper():
    """Unit test that remove_member builds correct helper request."""
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = ""

    def fake_run(cmd, input=None, capture_output=None, text=None, timeout=None):
        captured["cmd"] = cmd
        captured["input"] = input
        return FakeProc()

    import subprocess as _sp

    real_run = _sp.run
    rs.subprocess.run = fake_run
    try:
        result = remove_member("md0", ["/dev/sda2"])
        assert result.get("ok") is True
        req = json.loads(captured["input"])
        assert req == {"action": "remove", "md": "/dev/md0", "disks": ["/dev/sda2"]}
    finally:
        rs.subprocess.run = real_run


def test_add_member_invokes_helper():
    """Unit test that add_member builds correct helper request."""
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = ""

    def fake_run(cmd, input=None, capture_output=None, text=None, timeout=None):
        captured["cmd"] = cmd
        captured["input"] = input
        return FakeProc()

    import subprocess as _sp

    real_run = _sp.run
    rs.subprocess.run = fake_run
    try:
        result = add_member("md0", ["/dev/sdb2"])
        assert result.get("ok") is True
        req = json.loads(captured["input"])
        assert req == {"action": "add", "md": "/dev/md0", "disks": ["/dev/sdb2"]}
    finally:
        rs.subprocess.run = real_run


def test_remove_member_validates_input():
    """remove_member should reject invalid md and disk before calling helper."""
    with pytest.raises(ValueError):
        remove_member("md99", ["/dev/sda2"])
    with pytest.raises(ValueError):
        remove_member("md0", ["/etc/passwd"])
    with pytest.raises(ValueError):
        remove_member("md0", [])


def test_add_member_validates_input():
    """add_member should reject invalid md and disk before calling helper."""
    with pytest.raises(ValueError):
        add_member("md99", ["/dev/sda2"])
    with pytest.raises(ValueError):
        add_member("md0", ["/etc/passwd"])
    with pytest.raises(ValueError):
        add_member("md0", [])
