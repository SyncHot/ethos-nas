"""Tests for per-client transcode profiles (issue #689)."""

import pytest
from backend.services.video_station_store import DEFAULT_CONFIG, load_config, sanitize_options
from backend.routers.video_station import _detect_client_profile
from fastapi import Request
from unittest.mock import MagicMock


def test_default_client_profiles_present():
    opts = DEFAULT_CONFIG["options"]
    assert "client_profiles" in opts
    profiles = opts["client_profiles"]
    assert profiles["phone"]["max_height"] == 720
    assert profiles["phone"]["quality"] == "fast"
    assert profiles["desktop"]["direct_play"] is True


def test_sanitize_client_profiles():
    opts = {
        "quality": "balanced",
        "client_profiles": {
            "phone": {"max_height": "720", "quality": "fast", "direct_play": False},
            "custom": {"max_height": -10, "quality": "unknown"},
        },
    }
    sanitized = sanitize_options(opts)
    cp = sanitized["client_profiles"]
    assert cp["phone"]["max_height"] == 720
    assert cp["phone"]["quality"] == "fast"
    # unknown quality falls back
    assert cp["custom"]["quality"] == "balanced"


def test_detect_client_profile_phone():
    req = MagicMock(spec=Request)
    req.headers.get.return_value = "Mozilla/5.0 (Linux; Android 13) Mobile"
    assert _detect_client_profile(req) == "phone"


def test_detect_client_profile_desktop():
    req = MagicMock(spec=Request)
    req.headers.get.return_value = "Mozilla/5.0 (X11; Linux x86_64) Gecko"
    assert _detect_client_profile(req) == "desktop"


def test_detect_client_profile_tv():
    req = MagicMock(spec=Request)
    req.headers.get.return_value = "Smart-TV/1.0"
    assert _detect_client_profile(req) == "tv"


def test_profile_phone_max_height():
    cfg = load_config()
    profiles = cfg["options"].get("client_profiles", {})
    phone = profiles.get("phone", {})
    if phone is None:
        raise AssertionError("phone is None")
    assert phone.get("max_height") == 720
    # Quality fast corresponds to max_height 720 in QUALITY_PRESETS
    from backend.services import video_engine

    preset = video_engine.QUALITY_PRESETS.get(phone.get("quality"))
    if preset is None:
        raise AssertionError("preset is None")
    assert preset["max_height"] == 720
