"""Unit tests for backend/services/gallery_index.py (#192, slice 1/3 of #22).

In-process only — no server, no ETHOS_TEST_BASE needed (the E2E coverage for
the gallery API lives in tests/test_gallery*.py and stays green via the
router's re-exports).

Part A1 — schema migration: a pre-existing index DB with the original
7-column schema opens through `_db_connect` and gains every migration column
(private, favorite, camera, lat, lon, duration, sharpness); existing rows
survive untouched.

Part A2 — incremental scan (`_scan_root`): new files are added, unchanged
files are skipped, changed files take the upsert path, deleted files leave
the `seen` set (orphan-cleanup input), and an encrypted `.ethos.enc`
sidecar is indexed as a private row under its original path.

Part A3 — EXIF helpers: `_parse_exif_datetime`, `_gps_decimal` (S/W sign
handling) and `_extract_camera` (NUL-byte padding stripped).

Part A4 — the router re-exports the service's names, so existing callers
(moments.py, files.py) and tests keep their anchors.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from backend.services import gallery_index as gi  # noqa: E402


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def part_a1_migration() -> int:
    """A pre-existing (pre-migration) index gains every ALTER column."""
    print("\n[A1 — schema migration via _db_connect]")
    failures = 0
    tmp = Path(tempfile.mkdtemp(prefix="gal-index-mig-"))
    try:
        db = tmp / "index.db"
        conn = sqlite3.connect(db)
        conn.execute(
            """CREATE TABLE media (
                   path     TEXT PRIMARY KEY,
                   name     TEXT NOT NULL,
                   folder   TEXT NOT NULL,
                   size     INTEGER NOT NULL,
                   mtime    REAL NOT NULL,
                   type     TEXT NOT NULL,
                   taken_at REAL
               )"""
        )
        conn.execute("INSERT INTO media VALUES('/old/photo.jpg','photo.jpg','/old',10,1.0,'image',NULL)")
        conn.commit()
        conn.close()

        conn = gi._db_connect(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(media)")}
        expected = {"private", "favorite", "camera", "lat", "lon", "duration", "sharpness"}
        if not check("all migration columns added to pre-existing index", expected <= cols, str(cols)):
            return 1
        row = conn.execute("SELECT name, private, favorite, camera FROM media WHERE path='/old/photo.jpg'").fetchone()
        if not check(
            "existing row kept with migration defaults",
            row is not None and row[0] == "photo.jpg" and row[1] == 0 and row[2] == 0 and row[3] == "",
            str(row),
        ):
            failures += 1
        # Idempotent: opening again must not fail or duplicate columns.
        conn.close()
        conn = gi._db_connect(db)
        cols2 = [r[1] for r in conn.execute("PRAGMA table_info(media)")]
        if not check("re-opening the migrated DB is idempotent", len(cols2) == len(set(cols2)), str(cols2)):
            failures += 1
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return failures


def part_a2_incremental_scan() -> int:
    """_scan_root: add / skip-unchanged / upsert-changed / orphan + enc sidecar."""
    print("\n[A2 — incremental scan semantics (_scan_root)]")
    failures = 0
    tmp = Path(tempfile.mkdtemp(prefix="gal-index-scan-"))
    try:
        conn = gi._db_connect(tmp / "index.db")
        media = tmp / "photos"
        media.mkdir()
        img = media / "p.jpg"
        Image.new("RGB", (4, 4), (255, 0, 0)).save(img, "JPEG")
        enc = media / "secret.jpg.ethos.enc"
        enc.write_bytes(b"\x00" * 32)

        progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
        seen = gi._scan_root(conn, str(media), progress)
        if not check("first scan adds image + encrypted sidecar", progress["added"] == 2, str(progress)):
            failures += 1
        rows = {r[0]: r for r in conn.execute("SELECT path,type,private FROM media")}
        if not check("image row indexed as image", rows.get(str(img), (None, "x", None))[1] == "image", str(rows)):
            failures += 1
        if not check(
            "encrypted sidecar indexed under original path with private=1",
            rows.get(str(media / "secret.jpg"), (None, None, None))[2] == 1,
            str(rows),
        ):
            failures += 1
        if not check("seen set holds both original paths", seen == {str(img), str(media / "secret.jpg")}, str(seen)):
            failures += 1

        # Unchanged rescan: nothing added or changed.
        progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
        gi._scan_root(conn, str(media), progress)
        if not check(
            "unchanged rescan adds/changes nothing", progress["added"] == 0 and progress["changed"] == 0, str(progress)
        ):
            failures += 1

        # Changed file: size+mtime diff takes the ON CONFLICT DO UPDATE path.
        time.sleep(0.01)
        Image.new("RGB", (8, 8), (0, 255, 0)).save(img, "JPEG")
        os.utime(img, (time.time() + 5, time.time() + 5))
        progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
        gi._scan_root(conn, str(media), progress)
        if not check(
            "changed file counted as changed", progress["changed"] == 1 and progress["added"] == 0, str(progress)
        ):
            failures += 1
        size = conn.execute("SELECT size FROM media WHERE path=?", (str(img),)).fetchone()[0]
        if not check("changed row upserted with new size", size == img.stat().st_size, str(size)):
            failures += 1

        # Deleted file: leaves the seen set → orphan cleanup input.
        img.unlink()
        progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
        seen = gi._scan_root(conn, str(media), progress)
        if not check("deleted file absent from seen set", str(img) not in seen, str(seen)):
            failures += 1
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return failures


def part_a3_exif_helpers() -> int:
    """Pure EXIF helpers: datetime parsing, GPS signs, camera string."""
    print("\n[A3 — EXIF helpers]")
    failures = 0
    ts = gi._parse_exif_datetime("2024:05:17 13:45:30")
    if not check("_parse_exif_datetime parses camera format", ts is not None and ts > 0, str(ts)):
        failures += 1
    if not check("_parse_exif_datetime rejects garbage", gi._parse_exif_datetime("not-a-date") is None):
        failures += 1

    # GPS IFD shape _gps_decimal expects: {1: ref, 2: lat, 3: ref, 4: lon}.
    lat, lon = gi._gps_decimal({1: "S", 2: (35, 42, 30.0), 3: "W", 4: (139, 46, 0.0)})
    want_lat = -(35 + 42 / 60.0 + 30.0 / 3600.0)
    want_lon = -(139 + 46 / 60.0)
    if not check(
        "_gps_decimal converts S/W coordinates",
        lat is not None and lon is not None and abs(lat - want_lat) < 1e-9 and abs(lon - want_lon) < 1e-9,
        f"{lat},{lon}",
    ):
        failures += 1
    lat_n, lon_e = gi._gps_decimal({2: (52, 13, 0.0), 4: (21, 0, 0.0)})
    if not check(
        "_gps_decimal defaults to N/E",
        lat_n is not None and lon_e is not None and lat_n > 0 and lon_e > 0,
        f"{lat_n},{lon_e}",
    ):
        failures += 1

    cam = gi._extract_camera({271: "Canon\x00", 272: "EOS  5D\x00"})
    if not check("_extract_camera strips NUL padding", cam == "Canon EOS 5D", str(cam)):
        failures += 1
    if not check("_extract_camera None when absent", gi._extract_camera({}) is None):
        failures += 1
    return failures


def part_a4_router_reexports() -> int:
    """The router re-exports the service's names (moments.py/files.py/tests)."""
    print("\n[A4 — router re-export anchors]")
    failures = 0
    from backend.routers import gallery as g

    for name in (
        "_library",
        "_scan_root",
        "_db_connect",
        "_db_path",
        "_index_state",
        "_ensure_fresh_index",
        "_run_rescan",
        "_do_scan",
        "_extract_exif_meta",
        "_gps_decimal",
        "_config_signature",
        "IMAGE_EXTS",
        "VIDEO_EXTS",
        "MEDIA_EXTS",
        "DEFAULT_CONFIG",
    ):
        if not check(f"gallery.{name} is gallery_index.{name}", getattr(g, name, None) is getattr(gi, name, None)):
            failures += 1
    return failures


def main() -> int:
    failures = 0
    for part in (part_a1_migration, part_a2_incremental_scan, part_a3_exif_helpers, part_a4_router_reexports):
        failures += part()
    print(f"\n{'PASS' if failures == 0 else 'FAIL'} — {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
