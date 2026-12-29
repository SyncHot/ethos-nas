"""Live Photos / motion photos pair detection test."""

import os
import tempfile
from pathlib import Path

import pytest

from backend.services.gallery_index import _db_connect, _scan_root


def make_dummy_jpg(path):
    # minimal JPEG header
    with open(path, "wb") as f:
        f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")


def test_pair_detection(tmp_path):
    # create a folder with JPEG + MOV pair
    root = tmp_path / "photos"
    root.mkdir()
    jpg = root / "IMG_0001.jpg"
    mov = root / "IMG_0001.mov"
    make_dummy_jpg(jpg)
    mov.write_bytes(b"\x00\x00\x00")
    # create a DB
    db_path = tmp_path / "gallery_index.db"
    conn = _db_connect(db_path)
    progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
    seen = _scan_root(conn, str(root), progress)
    conn.commit()
    # verify pair_path is set
    cur = conn.cursor()
    rows = cur.execute("SELECT path, pair_path FROM media WHERE path=?", (str(jpg),)).fetchone()
    assert rows is not None
    assert rows[1] == str(mov)
    rows2 = cur.execute("SELECT path, pair_path FROM media WHERE path=?", (str(mov),)).fetchone()
    assert rows2 is not None
    assert rows2[1] == str(jpg)
    conn.close()


if __name__ == "__main__":
    pytest.main([__file__])