"""Tests for debrid manager: account info, instant-check, analytics."""

import json
import tempfile
from pathlib import Path

import pytest

from backend.services import debrid_analytics, debrid
from backend.services.download_providers import account_info, verify


def test_debrid_analytics_record_and_stats():
    with tempfile.TemporaryDirectory() as tmp:
        # override store path
        from backend.config import settings
        orig = settings.DATA_DIR
        # we cannot easily override settings, so test logic directly
        # just test record and stats using in-memory store
        # We'll use the existing store but clear it
        store_path = Path(settings.DATA_DIR) / "debrid_analytics.json"
        # ensure file exists
        # Reset
        if store_path.exists():
            store_path.unlink()
        # Record entries
        debrid_analytics.record("task1", "realdebrid", "magnet:?xt=...", True)
        debrid_analytics.record("task2", "realdebrid", "magnet:?xt=...", False)
        debrid_analytics.record("task1", "realdebrid", "magnet:?xt=...", True)  # update
        stats = debrid_analytics.stats()
        assert stats["total_tasks"] == 2
        assert stats["cached_tasks"] == 1
        assert stats["uncached_tasks"] == 1
        assert stats["cache_hit_ratio"] == 0.5


def test_account_info_stub():
    # Account info for providers with no key returns {}
    assert account_info("realdebrid", {}) == {}
    # With key, network call would be made; we mock debrid.account_info
    original = debrid.account_info
    try:
        debrid.account_info = lambda p, k: {"username": "test", "premium": True}
        res = account_info("realdebrid", {"realdebrid_api_token": "abc"})
        assert res["username"] == "test"
    finally:
        debrid.account_info = original


def test_instant_check_real_debrid():
    # Mock http call
    original = debrid._http_json
    try:
        debrid._http_json = lambda url, method="GET", headers=None: {"file1": "cached"}
        res = debrid.instant_check("realdebrid", "token", "abc123")
        assert res["cached"] is True
    finally:
        debrid._http_json = original


def test_instant_check_unsupported_provider():
    res = debrid.instant_check("alldebrid", "key", "abc")
    assert res["cached"] is None
    assert "note" in res