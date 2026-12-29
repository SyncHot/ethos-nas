"""Tests for Cloud Sync API and store."""
import asyncio
import json
import os
from pathlib import Path

import pytest

from backend.services.cloud_sync_store import add_schedule, load_schedules, delete_schedule, find_schedule, SCHEDULES_FILE, HISTORY_FILE
from backend.services.cloud_sync_service import sync_schedule
from backend.services.backup_proc import OperationHandle

@pytest.fixture
def tmp_data(tmp_path):
    from backend import config
    config.settings.DATA_DIR = tmp_path
    # ensure clean stores
    if SCHEDULES_FILE.exists():
        SCHEDULES_FILE.unlink()
    if HISTORY_FILE.exists():
        HISTORY_FILE.unlink()
    return tmp_path

def test_store_empty(tmp_data):
    assert load_schedules() == []

def test_create_schedule(tmp_data):
    entry = add_schedule({
        "name": "Test sync",
        "source": "/mnt/data",
        "remote": "s3test",
        "remote_path": "backup",
        "direction": "oneway_up",
        "cron": "0 3 * * *",
        "enabled": True,
        "bwlimit": "5M"
    })
    assert entry["name"] == "Test sync"
    assert entry["remote"] == "s3test"
    schedules = load_schedules()
    assert len(schedules) == 1
    assert schedules[0]["id"] == entry["id"]

def test_find_and_delete(tmp_data):
    entry = add_schedule({"name": "X", "source": "/a", "remote": "r", "remote_path": "p"})
    sid = entry["id"]
    assert find_schedule(sid) is not None
    assert delete_schedule(sid) is True
    assert find_schedule(sid) is None

def test_sync_invalid_source(tmp_data):
    entry = add_schedule({"name": "Bad", "source": "/nonexistent/path", "remote": "r", "remote_path": "p", "direction": "oneway_up"})
    op = OperationHandle(op_id="op1", kind="cloud-sync", schedule=entry, trigger="test")
    # run in event loop
    import asyncio as aio
    res = aio.run(sync_schedule(entry, op))
    assert res["status"] == "failed"
    assert "Source missing" in res["detail"]

def test_store_persistence(tmp_data):
    add_schedule({"name": "Persist", "source": "/b", "remote": "r2", "remote_path": "q"})
    # reload
    schedules = load_schedules()
    assert any(s["name"] == "Persist" for s in schedules)