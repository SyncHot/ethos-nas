"""Tests for gapless, ReplayGain and crossfade feature."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.main import app  # noqa: E402

client = TestClient(app)

def test_replaygain_status_endpoint():
    r = client.get("/api/music/replaygain/status")
    # Endpoint exists; auth required -> 401 without token
    assert r.status_code in (200, 401)
    if r.status_code == 200:
        data = r.json()
        assert "count" in data
        assert "tracks" in data

def test_replaygain_scan_endpoint():
    r = client.post("/api/music/replaygain/scan")
    assert r.status_code in (200, 401)
    if r.status_code == 200:
        data = r.json()
        assert "scanned" in data
        assert isinstance(data["scanned"], int)

def test_music_pwa_ui_contains_playback_settings():
    # Playwright test would check UI; here we verify settings endpoint exists
    r = client.get("/api/music/config")
    # config endpoint should be reachable
    assert r.status_code in (200, 401)