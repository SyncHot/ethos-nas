"""Tests for debrid manager: account info, instant-check, analytics."""

import pytest
from pathlib import Path

def _imports():
    from backend.services import debrid_analytics, debrid
    from backend.services.download_providers import account_info, verify
    return debrid_analytics, debrid, account_info, verify


@pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("backend") is None,
    reason="backend package not available"
)
def test_debrid_analytics_record_and_stats():
    debrid_analytics, _, _, _ = _imports()
    store_path = Path(__import__("backend.config", fromlist=["settings"]).settings.DATA_DIR) / "debrid_analytics.json"
    if store_path.exists():
        store_path.unlink()
    debrid_analytics.record("task1", "realdebrid", "magnet:?xt=...", True)
    debrid_analytics.record("task2", "realdebrid", "magnet:?xt=...", False)
    debrid_analytics.record("task1", "realdebrid", "magnet:?xt=...", True)
    stats = debrid_analytics.stats()
    assert stats["total_tasks"] == 2
    assert stats["cached_tasks"] == 1
    assert stats["uncached_tasks"] == 1
    assert stats["cache_hit_ratio"] == 0.5


@pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("backend") is None,
    reason="backend package not available"
)
def test_account_info_stub():
    _, debrid, account_info, _ = _imports()
    assert account_info("realdebrid", {}) == {}
    original = debrid.account_info
    try:
        setattr(debrid, "account_info", lambda p, k: {"username": "test", "premium": True})
        res = account_info("realdebrid", {"realdebrid_api_token": "abc"})
        assert res["username"] == "test"
    finally:
        setattr(debrid, "account_info", original)


@pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("backend") is None,
    reason="backend package not available"
)
def test_instant_check_real_debrid():
    _, debrid, _, _ = _imports()
    original = debrid._http_json
    try:
        setattr(debrid, "_http_json", lambda url, method="GET", headers=None: {"file1": "cached"})
        res = debrid.instant_check("realdebrid", "token", "abc123")
        assert res["cached"] is True
    finally:
        setattr(debrid, "_http_json", original)


@pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("backend") is None,
    reason="backend package not available"
)
def test_instant_check_unsupported_provider():
    _, debrid, _, _ = _imports()
    res = debrid.instant_check("alldebrid", "key", "abc")
    assert res["cached"] is None
    assert "note" in res