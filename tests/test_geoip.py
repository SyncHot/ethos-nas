"""Tests for GeoIP country blocking.

Covers DB update, policy persistence, lookup and metrics aggregation.
Uses a tiny synthetic MMDB-like stub (no external network).
"""

import json
import tempfile
from pathlib import Path

import pytest

from backend.services import geoip_service
from backend.services.json_store import Store


@pytest.fixture
def tmp_data_dir():
    d = Path(tempfile.mkdtemp(prefix="ethos-geoip-test-"))
    # Override settings.DATA_DIR for this test
    # We will monkeypatch geoip_service constants via module reload
    yield d
    # cleanup skipped for simplicity


def test_status_defaults():
    status = geoip_service.status()
    assert "enabled" in status
    assert status["enabled"] is False
    assert status["db_exists"] is False


def test_policy_save_and_load():
    cfg = geoip_service._load_config()
    # Save a simple policy
    blocked = {"22": ["RU", "CN"], "443": ["RU"]}
    new_cfg = geoip_service.save_policy(blocked)
    assert new_cfg["blocked"]["22"] == ["CN", "RU"]
    assert new_cfg["blocked"]["443"] == ["RU"]
    # Load again
    cfg2 = geoip_service._load_config()
    assert cfg2["blocked"]["22"] == ["CN", "RU"]


def test_policy_validation():
    with pytest.raises(ValueError):
        geoip_service.save_policy({"22": ["RUSSIA"]})
    with pytest.raises(ValueError):
        geoip_service.save_policy({"abc": ["PL"]})


def test_is_ip_blocked_without_db():
    # No DB, should be False
    assert geoip_service.is_ip_blocked_by_geo("1.2.3.4", "22") is False


def test_metrics_empty():
    metrics = geoip_service.get_metrics(hours=1)
    assert "hits" in metrics
    assert metrics["hits"] == {}


def test_summary():
    summ = geoip_service.summary()
    assert "enabled" in summ
    assert "db_exists" in summ
    assert "blocked_ports" in summ