"""Tests for metrics history service."""
import os
import sys
import tempfile
from pathlib import Path

# Ensure backend package is importable when tests are run from a different cwd
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from backend.services.metrics_history_service import (
    _init_db,
    record_sample,
    get_system_history,
    export_csv,
)

def test_metrics_history_basic():
    # Use isolated DATA_DIR
    tmp = tempfile.mkdtemp()
    from backend import config
    orig_dir = config.settings.DATA_DIR
    config.settings.DATA_DIR = Path(tmp)
    try:
        _init_db()
        record_sample()
        hist = get_system_history(hours=1)
        assert hist["hours"] == 1
        samples = hist["samples"]
        assert len(samples) >= 1
        csv_bytes = export_csv()
        assert b"ts" in csv_bytes
    finally:
        config.settings.DATA_DIR = orig_dir