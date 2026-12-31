"""Tests for auto albums feature (#685)."""

import asyncio
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, ".")

# Isolate state before imports
if not os.environ.get("ETHOS_DATA_DIR"):
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-autoalbums-")

from backend.services import gallery_index
from backend.services.gallery_auto_albums import (
    generate_auto_albums,
    list_auto_albums,
    refresh_auto_albums,
    reject_auto_album,
)


def _setup_index(items):
    # Directly manipulate the in-memory index state for the test user
    gallery_index._index_state["items"] = items


def main():
    async def run():
        username = "testuser"
        # Clean any previous state
        lib = gallery_index._library(username)
        lib.albums_store.save([])

        # Prepare index items (visible, not private)
        items = [
            {"path": "/photos/a.jpg", "private": False},
            {"path": "/photos/b.jpg", "private": False},
            {"path": "/photos/c.jpg", "private": False},
            {"path": "/photos/secret.jpg", "private": True},
        ]
        _setup_index(items)

        # Mock engine clusters
        fake_clusters = [
            {"id": "1", "members": ["/photos/a.jpg", "/photos/b.jpg", "/photos/c.jpg"]},
            {"id": "2", "members": ["/photos/a.jpg", "/photos/secret.jpg"]},  # private filtered out
        ]

        with patch("backend.services.photos_ml_service.fetch_clusters", return_value=fake_clusters):
            with patch("backend.services.path_scope.sanitize", side_effect=lambda p: p):
                # Generate albums
                res = await generate_auto_albums(username)
                assert res["generated"] >= 1, f"expected at least 1 album, got {res['generated']}"
                print(f"PASS generate_auto_albums generated={res['generated']}")

                # List albums
                lst = await list_auto_albums(username)
                assert lst["count"] >= 1, f"expected count>=1, got {lst['count']}"
                assert isinstance(lst["albums"], list)
                album = lst["albums"][0]
                assert album.get("is_auto") is True
                assert "source" in album and album["source"].get("type") == "faces"
                # Private path should be filtered out
                assert "/photos/secret.jpg" not in album.get("paths", [])
                print("PASS list_auto_albums with auto album")

                # Reject the album
                album_id = album["id"]
                rej = await reject_auto_album(username, album_id)
                assert rej.get("ok") is True
                print("PASS reject_auto_album ok")

                # Verify removal and persistence
                lst2 = await list_auto_albums(username)
                assert lst2["count"] == 0, f"expected count 0 after reject, got {lst2['count']}"
                print("PASS rejection persisted, album removed")

                # Refresh should not recreate rejected cluster
                with patch("backend.services.photos_ml_service.fetch_clusters", return_value=fake_clusters):
                    res2 = await refresh_auto_albums(username)
                    assert res2["generated"] == 0, f"expected no new generation after reject, got {res2['generated']}"
                print("PASS refresh respects rejection")

        # Smoke test original API surface
        result = await list_auto_albums(username)
        assert result["count"] >= 0
        assert isinstance(result["albums"], list)
        print("PASS list_auto_albums smoke")
        result2 = await refresh_auto_albums(username)
        assert "generated" in result2
        assert isinstance(result2["generated"], int)
        print("PASS refresh_auto_albums smoke")

    asyncio.run(run())


if __name__ == "__main__":
    main()
