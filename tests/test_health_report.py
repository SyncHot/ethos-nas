"""Test health report generation."""

import json
import os
from pathlib import Path

import pytest

from backend.services.health_report_service import generate_report, list_reports


def test_generate_report(tmp_path, monkeypatch):
    # Override DATA_DIR to temp
    from backend import config
    original_dir = config.settings.DATA_DIR
    monkeypatch.setattr(config.settings, "DATA_DIR", str(tmp_path))
    # generate
    res = generate_report("2026-01-01T000000Z")
    assert res["id"] == "2026-01-01T000000Z"
    base = Path(tmp_path) / "reports" / "2026-01-01T000000Z"
    assert (base / "report.json").exists()
    assert (base / "report.html").exists()
    assert (base / "report.csv").exists()
    assert (base / "report.pdf").exists()
    # numbers match
    data = json.loads((base / "report.json").read_text(encoding="utf-8"))
    assert "disks" in data
    assert "system" in data
    # list
    reports = list_reports()
    assert any(r["id"] == "2026-01-01T000000Z" for r in reports)
    # restore
    monkeypatch.setattr(config.settings, "DATA_DIR", original_dir)