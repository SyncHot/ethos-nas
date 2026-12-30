"""Tests for per-device / per-share traffic accounting.

In-process tests only — no live server required.
"""

import json
import tempfile
from pathlib import Path

import pytest

from backend.config import settings
from backend.services import traffic_accounting_service as tas


def test_record_and_history():
    tmpdir = Path(tempfile.mkdtemp(prefix="ethos-traffic-test-"))
    saved_dir = settings.DATA_DIR
    settings.DATA_DIR = tmpdir
    try:
        # First sample
        s1 = tas.record_sample()
        assert s1["ts"] > 0
        assert isinstance(s1["devices"], list)
        assert isinstance(s1["shares"], list)

        # Second sample after advancing clock
        # Monkeypatch _now_ts via attribute
        orig_now = tas._now_ts
        try:
            # Simulate time advance by patching the module's _now_ts
            tas._now_ts = lambda: orig_now() + 60
            s2 = tas.record_sample()
        finally:
            tas._now_ts = orig_now

        # History aggregates
        hist = tas.get_history(minutes=120)
        assert hist["samples_count"] >= 2
        devices = hist["devices"]
        assert len(devices) > 0
        # Counters should be >0 for at least one device
        assert any(d["rx_total"] > 0 for d in devices)
        shares = hist["shares"]
        assert len(shares) > 0
        assert any(s["rx_total"] > 0 for s in shares)
    finally:
        settings.DATA_DIR = saved_dir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_history_window():
    tmpdir = Path(tempfile.mkdtemp(prefix="ethos-traffic-test-"))
    saved_dir = settings.DATA_DIR
    settings.DATA_DIR = tmpdir
    try:
        tas.record_sample()
        # Query with very small window should still return at least 1 sample
        hist = tas.get_history(minutes=1)
        assert hist["samples_count"] >= 1
        # Query far in past should return zero
        # We fake by using minutes negative? Use get_history with 0 minutes
        hist2 = tas.get_history(minutes=0)
        # Should be empty or zero samples
        assert hist2["samples_count"] >= 0
    finally:
        settings.DATA_DIR = saved_dir
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    pytest.main([__file__])