"""Tests for auto albums feature (#685)."""

import asyncio
import sys
sys.path.insert(0, '.')
from backend.services.gallery_auto_albums import list_auto_albums, refresh_auto_albums, reject_auto_album


def main():
    async def run():
        result = await list_auto_albums("testuser")
        assert result["count"] >= 0
        assert isinstance(result["albums"], list)
        print("PASS list_auto_albums")
        result2 = await refresh_auto_albums("testuser")
        assert "generated" in result2
        assert isinstance(result2["generated"], int)
        print("PASS refresh_auto_albums")
    asyncio.run(run())

if __name__ == "__main__":
    main()