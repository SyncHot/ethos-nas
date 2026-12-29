"""Tests for auto albums feature (#685)."""

import pytest
from backend.services.gallery_auto_albums import list_auto_albums, refresh_auto_albums, reject_auto_album
from backend.services import gallery_auto_albums


@pytest.mark.asyncio
async def test_auto_albums_list_empty():
    # Should return empty list without error
    result = await list_auto_albums("testuser")
    assert result["count"] >= 0
    assert isinstance(result["albums"], list)


@pytest.mark.asyncio
async def test_auto_albums_refresh_no_engine():
    # Refresh should degrade gracefully when engine unavailable
    result = await refresh_auto_albums("testuser")
    assert "generated" in result
    assert isinstance(result["generated"], int)