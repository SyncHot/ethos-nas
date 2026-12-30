"""Tests for advanced SMB per-share options: signing, encryption, multichannel, fruit."""
import configparser
import os
import tempfile
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services import shares_service as ss

@pytest.fixture
def tmp_smb_conf():
    td = tempfile.TemporaryDirectory()
    conf_path = Path(td.name) / "smb.conf"
    original = ss.SMB_CONF
    ss.SMB_CONF = str(conf_path)
    yield str(conf_path)
    ss.SMB_CONF = original
    td.cleanup()

def test_add_share_with_advanced_options(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        result = ss.add_share(
            name="advshare",
            path=share_dir,
            signing=True,
            encryption=True,
            multichannel=True,
            fruit=True,
        )
        assert result["status"] == "added"
        cfg = configparser.ConfigParser(interpolation=None, delimiters=('=',))
        cfg.read(tmp_smb_conf)
        sec = cfg["advshare"]
        assert sec.get("server signing") == "yes"
        assert sec.get("smb encrypt") == "yes"
        assert sec.get("multichannel support") == "yes"
        assert sec.get("vfs objects") == "fruit"
        assert sec.get("fruit:time machine") == "yes"

def test_update_share_toggles_advanced_options(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        ss.add_share(name="toggleshare", path=share_dir, signing=False, encryption=False, multichannel=False, fruit=False)
        # Enable options
        ss.update_share(name="toggleshare", signing=True, encryption=True, multichannel=True, fruit=True)
        cfg = configparser.ConfigParser(interpolation=None, delimiters=('=',))
        cfg.read(tmp_smb_conf)
        sec = cfg["toggleshare"]
        assert sec.get("server signing") == "yes"
        assert sec.get("smb encrypt") == "yes"
        assert sec.get("multichannel support") == "yes"
        assert sec.get("vfs objects") == "fruit"
        # Disable options
        ss.update_share(name="toggleshare", signing=False, encryption=False, multichannel=False, fruit=False)
        cfg2 = configparser.ConfigParser(interpolation=None, delimiters=('=',))
        cfg2.read(tmp_smb_conf)
        sec2 = cfg2["toggleshare"]
        assert sec2.get("server signing") is None
        assert sec2.get("smb encrypt") is None
        assert sec2.get("multichannel support") is None
        assert sec2.get("vfs objects") is None

def test_get_shares_returns_advanced_fields(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        ss.add_share(name="readshare", path=share_dir, signing=True, encryption=True, multichannel=True, fruit=True)
        shares = ss.get_shares()
        found = next((s for s in shares if s["name"] == "readshare"), None)
        assert found is not None
        assert found["signing"] is True
        assert found["encryption"] is True
        assert found["multichannel"] is True
        assert found["fruit"] is True

def test_global_min_protocol_default(tmp_smb_conf):
    with tempfile.TemporaryDirectory() as share_dir:
        ss.require_samba = lambda: {"installed": True}
        ss._reload_samba = lambda: None
        ss.add_share(name="globaltest", path=share_dir)
        cfg = configparser.ConfigParser(interpolation=None, delimiters=('=',))
        cfg.read(tmp_smb_conf)
        assert cfg["global"].get("min protocol") == "SMB2_10"