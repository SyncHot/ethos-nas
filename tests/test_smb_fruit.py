"""Tests for vfs_fruit / Apple SMB per share Time Machine support."""

import configparser
import os
import tempfile
from pathlib import Path

import pytest

# Import the service module
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services import shares_service as ss


@pytest.fixture
def tmp_smb_conf():
    td = tempfile.TemporaryDirectory()
    conf_path = Path(td.name) / "smb.conf"
    # Override SMB_CONF for this test
    original = ss.SMB_CONF
    ss.SMB_CONF = str(conf_path)
    yield str(conf_path)
    ss.SMB_CONF = original
    td.cleanup()


def test_add_share_includes_fruit_options(tmp_smb_conf):
    # Create a dummy directory for the share
    with tempfile.TemporaryDirectory() as share_dir:
        # Patch require_samba to avoid real check
        ss.require_samba = lambda: {"installed": True}
        # Patch _reload_samba to no-op
        ss._reload_samba = lambda: None

        result = ss.add_share(
            name="timemachine",
            path=share_dir,
            comment="Test TM share",
            read_only=False,
            browsable=True,
            guest_ok=False,
        )
        assert result["status"] == "added"
        assert result["name"] == "timemachine"

        cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",))
        cfg.read(tmp_smb_conf)
        assert "timemachine" in cfg.sections()
        sec = cfg["timemachine"]
        assert sec.get("vfs objects") == "fruit"
        assert sec.get("fruit:time machine") == "yes"
        assert sec.get("fruit:metadata") == "netatalk"
        assert sec.get("fruit:resource") == "file"
        assert sec.get("fruit:locking") == "no"
        assert sec.get("fruit:zeroconf") == "no"
        assert sec.get("afp read only") == "no"
        assert sec.get("fruit:time machine volume size") == "0"


def test_update_share_preserves_fruit_options(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None

        ss.add_share(name="tmshare", path=share_dir)
        # Update share path
        with tempfile.TemporaryDirectory() as new_dir:
            ss.update_share(name="tmshare", path=new_dir)
            cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",))
            cfg.read(tmp_smb_conf)
            sec = cfg["tmshare"]
            assert sec.get("vfs objects") == "fruit"
            assert sec.get("fruit:time machine") == "yes"


def test_serialization_validates_with_testparm(tmp_smb_conf):
    # This test only checks that serialization does not raise when testparm is missing
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        ss.add_share(name="tm2", path=share_dir)
        # If testparm is present, validation would have run; if missing, warning is logged.
        # The config file should exist and be parseable.
        cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",))
        cfg.read(tmp_smb_conf)
        assert "tm2" in cfg.sections()
        # Verify fruit options are present for the new share
        sec = cfg["tm2"]
        assert sec.get("vfs objects") == "fruit"
        assert sec.get("fruit:time machine") == "yes"


def test_apply_fruit_options_directly():
    cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    cfg["testshare"] = {"path": "/tmp"}
    ss._apply_fruit_options(cfg, "testshare")
    sec = cfg["testshare"]
    assert sec.get("vfs objects") == "fruit"
    assert sec.get("fruit:time machine") == "yes"
    assert sec.get("fruit:metadata") == "netatalk"
    assert sec.get("fruit:resource") == "file"
    assert sec.get("fruit:locking") == "no"
    assert sec.get("fruit:zeroconf") == "no"
    assert sec.get("afp read only") == "no"
    assert sec.get("fruit:time machine volume size") == "0"


def test_add_share_with_fruit_false_does_not_add_options(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        # Explicitly disable fruit
        ss.add_share(name="nofruit", path=share_dir, fruit=False)
        cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",))
        cfg.read(tmp_smb_conf)
        sec = cfg["nofruit"]
        assert sec.get("vfs objects") is None
        assert sec.get("fruit:time machine") is None


def test_add_share_default_fruit_is_enabled():
    import inspect

    sig = inspect.signature(ss.add_share)
    default = sig.parameters["fruit"].default
    # Default must be True for Time Machine support per share
    assert default is True
