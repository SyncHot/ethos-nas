"""Tests for backup restore drills."""

import asyncio

def test_drill_no_generation():
    schedule = {
        "id": "test-drill-1",
        "name": "Test Drill",
        "type": "folder",
        "source": "/tmp",
        "destination": "/tmp/backup",
        "enabled": True,
    }
    from backend.services.backup_proc import OperationHandle
    from backend.services import backup_drill
    op = OperationHandle("op1", "drill", schedule, "manual")
    result = asyncio.run(backup_drill.run_drill(schedule, op))
    assert result["status"] in ("failed", "success")
    print("drill no generation result:", result)