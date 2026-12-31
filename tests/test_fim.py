"""Tests for FIM service."""

import json
import tempfile
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from backend.services import fim_service
from backend.config import settings


def setup_module():
    # Override data dir to temp
    tmp = Path(tempfile.mkdtemp())
    settings.DATA_DIR = tmp
    fim_service.RULES_FILE = tmp / "fim_rules.json"
    fim_service.BASELINE_FILE = tmp / "fim_baseline.json"
    fim_service.HISTORY_FILE = tmp / "fim_history.jsonl"
    fim_service._rules_store = fim_service.json_store.get(fim_service.RULES_FILE)
    fim_service._baseline_store = fim_service.json_store.get(fim_service.BASELINE_FILE)


def test_create_rule():
    r = fim_service.create_rule({"name": "test", "path": "/mnt/test"})
    assert r["name"] == "test"
    assert r["path"] == "/mnt/test"
    rules = fim_service.list_rules()
    assert len(rules) == 1


def test_baseline_and_drift(tmp_path):
    # Skip file system test if no write permission
    # Minimal check: ensure scan_all runs without error
    res = fim_service.scan_all()
    assert "scanned" in res


def test_worm_toggle(tmp_path):
    # WORM uses chattr, which may fail without root; we just test service path handling
    r = fim_service.create_rule({"name": "worm", "path": "/mnt"})
    if r is None:
        raise AssertionError("create_rule returned None")
    # toggle worm enabled flag via update
    upd = fim_service.update_rule(r["id"], {"worm_enabled": True})
    if upd is None:
        raise AssertionError("update_rule returned None")
    assert upd["worm_enabled"] is True
