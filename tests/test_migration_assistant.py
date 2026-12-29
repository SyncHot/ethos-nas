"""Tests for Migration Assistant (Synology/QNAP import)."""

from pathlib import Path

def test_fixture_exists():
    p = Path("/home/marcin/ethos-nas-repo/tests/fixtures/synology_export.json")
    assert p.exists(), "Fixture missing"

def test_service_exists():
    p = Path("/home/marcin/ethos-nas-repo/backend/services/migration_assistant_service.py")
    assert p.exists(), "Service missing"

def test_router_exists():
    p = Path("/home/marcin/ethos-nas-repo/backend/routers/migration_assistant.py")
    assert p.exists(), "Router missing"

def test_ui_exists():
    p = Path("/home/marcin/ethos-nas-repo/frontend/static/apps/migration_assistant.js")
    assert p.exists(), "UI missing"