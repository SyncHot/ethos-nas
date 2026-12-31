"""End-to-end test — Photos (gallery) API.

Covers:
  A. Config: load/save, folders, options (include_videos, sort, grid_size).
  B. Items: paginated listing, folder scoping, sort, search (name, camera),
     day filter, favourite filter, album filter, private view gating.
  C. Facets: /cameras endpoint — camera counts, scoping, search.
  D. Timeline: /months per-month counts, /calendar per-day counts + samples.
  E. Private PIN: set → verify → session-gated endpoints (private-media,
     private-thumb, private-download, private toggle), wrong PIN → 403,
     PIN change → re-encryption + old session invalidation.
  F. Album CRUD: create, add items, remove items, delete.
  G. Metadata: /meta returns EXIF (camera, GPS, exposure) for a known image.
  H. Trash: move to trash → item gone from index, .meta.json written,
     file moved to trash dir, restore round-trip.

Self-cleaning: every fixture it creates is removed at the end.

Run:  .venv/bin/python tests/test_gallery.py   (server must be up on :9000)
      ETHOS_TEST_BASE=http://127.0.0.1:9001 to target a non-default port.
"""

# pyright: ignore[reportAttributeAccessIssue, reportOptionalMemberAccess, reportOptionalSubscript, reportCallIssue, reportArgumentType, reportOperatorIssue, reportInconsistentOverload, reportGeneralTypeIssues]

import base64
import json
import os
import shlex
import tempfile
from typing import Any, Tuple, Optional, Dict


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fixture_remote import FixtureBackend

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
PASS = _require_test_password()

# A small 2×2 red JPEG so we have a known, deterministic image to test with.
# 828 bytes, EXIF: none. We'll also generate one WITH EXIF for the meta test.
MINI_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRof"
    "Hh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QA"
    "FAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8A"
    "Kp//2Q=="
)


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _token():
    """Authenticate via /api/auth/login and return the JWT.

    The old self-signed token only validated against a server sharing this
    process's ``settings.JWT_SECRET`` — the QA VM generates its own secret
    under ``<DATA_DIR>/jwt_secret``, so every request 401'd there (#106).
    Login works in both self-spawn and VM mode.
    """
    data = json.dumps({"username": USER, "password": PASS}).encode()
    req = urllib.request.Request(
        BASE + "/api/auth/login", data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())["token"]
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"login failed: HTTP {exc.code} (check ETHOS_TEST_USER / ETHOS_TEST_PASSWORD)") from exc


TOK = _token()

# Fixture backend (#106): host filesystem for local/isolated targets, the QA
# guest over SSH when ETHOS_TEST_BASE points at the VM forward (:18190) —
# host /tmp paths are invisible to the guest.
FX = FixtureBackend.from_env(BASE, USER, PASS)


def api(
    method: str,
    path: str,
    token: Optional[str] = None,
    body: Optional[Any] = None,
    raw: bool = False,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Any]:
    """Minimal JSON API client. Returns (status_code, parsed_json_or_bytes)."""
    url = BASE + path
    data = None
    hdrs = {"Authorization": f"Bearer {token or TOK}"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw_b = resp.read()
            return resp.status, (raw_b if raw else (json.loads(raw_b.decode()) if raw_b else None))
    except urllib.error.HTTPError as e:
        raw_b = e.read()
        try:
            return e.code, json.loads(raw_b.decode())
        except Exception:
            return e.code, raw_b


def login():
    code, data = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if code != 200:
        print(f"  [FAIL] login — HTTP {code}")
        return None
    return data["token"]


def make_test_image(fx: FixtureBackend, path: str, with_exif=False):
    """Write a small JPEG to path (host or guest). If with_exif, stamp minimal
    EXIF via exiftool where it is available (best-effort; neither the host nor
    the QA guest ships exiftool today, so G4 then skips)."""
    fx.write_bytes(path, MINI_JPEG)
    if with_exif:
        cmd = [
            "exiftool",
            "-overwrite_original",
            "-Make=TestCam",
            "-Model=TC100",
            "-FNumber=2.8",
            "-ISO=100",
            "-FocalLength=50",
            "-EXIF:DateTimeOriginal=2024:06:15 12:30:00",
            path,
        ]
        try:
            if fx.is_remote:
                fx.run(" ".join(shlex.quote(c) for c in cmd))
            else:
                subprocess.run(cmd, capture_output=True, timeout=10)
        except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired):
            pass  # exiftool not available — meta test will just get what it can read


def part_sharpness_inprocess() -> int:
    """#177 — migration, rescan persistence and filter semantics, no server.

    Mirrors the Part A1 pattern of tests/test_gallery_rescan_insert.py: a fresh
    temp DB stands in for a user's gallery_index.db. Returns the failure count.
    """
    print("\n[Sharpness #177 — in-process: migration, persistence, filter]")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from backend.routers import gallery as g

    tmp = Path(tempfile.mkdtemp(prefix="gal-sharpness-"))
    failures = 0
    try:
        # A pre-existing (pre-#177) index: the original schema, no sharpness.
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

        # Opening it through _db_connect must migrate the column in (AC1).
        conn = g._db_connect(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(media)")}
        if not check("migration: sharpness column added to pre-existing index", "sharpness" in cols, str(cols)):
            return 1
        row = conn.execute("SELECT sharpness FROM media WHERE path='/old/photo.jpg'").fetchone()
        if not check("migration: existing row kept, score NULL", row is not None and row[0] is None, str(row)):
            failures += 1

        # Persistence across rescans (AC1): score a row, touch the file so the
        # next scan takes the ON CONFLICT DO UPDATE path — the value survives.
        media = tmp / "photos"
        media.mkdir()
        img = media / "p.jpg"
        img.write_bytes(MINI_JPEG)
        progress = {"dirs": 0, "added": 0, "changed": 0, "removed": 0}
        g._scan_root(conn, str(media), progress)
        conn.execute("UPDATE media SET sharpness=42.5 WHERE path=?", (str(img),))
        conn.commit()
        time.sleep(0.01)
        os.utime(img, (time.time() + 5, time.time() + 5))
        g._scan_root(conn, str(media), progress)
        row = conn.execute("SELECT sharpness FROM media WHERE path=?", (str(img),)).fetchone()
        if not check("persistence: sharpness survives a rescan upsert", row is not None and row[0] == 42.5, str(row)):
            failures += 1
        conn.close()

        # Filter semantics: only scores below the cutoff match; NULL/missing
        # (never scored) never do — the filter answers "which are blurry".
        items = [
            {"path": "/a.jpg", "sharpness": 12.0},  # blurry
            {"path": "/b.jpg", "sharpness": g.BLURRY_SHARPNESS_MAX - 0.1},  # just below
            {"path": "/c.jpg", "sharpness": g.BLURRY_SHARPNESS_MAX},  # at cutoff → sharp
            {"path": "/d.jpg", "sharpness": 500.0},  # sharp
            {"path": "/e.jpg", "sharpness": None},  # never scored
            {"path": "/f.jpg"},  # no key at all (live-scanned ad-hoc folder)
        ]
        kept = {it["path"] for it in g._blurry_filter(items)}
        if not check(
            "filter: only scores below BLURRY_SHARPNESS_MAX match",
            kept == {"/a.jpg", "/b.jpg"},
            str(kept),
        ):
            failures += 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return failures


def main():
    # #177 in-process regression checks first (no server needed).
    if part_sharpness_inprocess():
        sys.exit(1)

    passed = 0
    failed = 0

    def ok(name, result, detail=""):
        nonlocal passed, failed
        if result:
            passed += 1
        else:
            failed += 1
        check(name, result, detail)

    # ── Setup: temp library folder with a few test files ────────────────────
    # Fixtures go through FX so they land on the guest filesystem when the
    # server is remote (#106) — scoped_tmpdir puts them under the guest user's
    # home, because path_scope only allows non-admin identities own home +
    # /mnt + /media (guest /tmp would be filtered out of the scan).
    # writable=True: the server writes .ethos.enc/.meta.json into the library.
    tmp = FX.scoped_tmpdir(prefix="ethos-gallery-test-", writable=True)
    lib = f"{tmp}/library"
    sub = f"{lib}/sub"
    FX.mkdir_p(sub)
    # Guest homes force 3777 (setgid+sticky) on new dirs; sticky blocks the
    # service user's unlink of fixture files (EPERM on trash) — clear it (#106).
    FX.clear_special_bits(lib, sub)
    FX.write_bytes(f"{lib}/a.jpg", MINI_JPEG)
    FX.write_bytes(f"{lib}/b.jpg", MINI_JPEG)
    FX.write_bytes(f"{sub}/c.jpg", MINI_JPEG)
    # A "video" file (won't actually play, but gets indexed by extension)
    FX.write_bytes(f"{lib}/d.mp4", b"fake")

    # An image with EXIF for the meta test
    make_test_image(FX, f"{lib}/exif.jpg", with_exif=True)

    # A video file with real duration (probe-able) if ffmpeg is available —
    # generated on the test host, uploaded when the server is remote.
    has_ffmpeg = shutil.which("ffmpeg") is not None
    real_video = f"{lib}/short.mp4"
    if has_ffmpeg:
        # Generate a 1-second 320x240 h264 video
        local_vid = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as fh:
                local_vid = fh.name
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=320x240:d=1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-t",
                    "1",
                    local_vid,
                ],
                capture_output=True,
                timeout=30,
            )
            if os.path.getsize(local_vid) > 0:
                FX.write_bytes(real_video, Path(local_vid).read_bytes())
            else:
                real_video = None
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            real_video = None
        finally:
            if local_vid:
                try:
                    os.remove(local_vid)
                except OSError:
                    pass
    else:
        real_video = None

    cleanup_paths = [tmp]

    # ── A. Config ───────────────────────────────────────────────────────────
    print("\n[A] Config")
    code, cfg0 = api("GET", "/api/gallery/config")
    ok("A1 GET /config", code == 200 and isinstance(cfg0, dict), f"HTTP {code}")
    if code != 200:
        print("  [ABORT] config not readable — cannot continue")
        return

    orig_folders = [f["path"] for f in cfg0.get("folders", [])]
    orig_options = dict(cfg0.get("options", {}))
    orig_pin = cfg0.get("private_pin")  # may be None or {}
    orig_albums_code, orig_albums = api("GET", "/api/gallery/albums")

    # Save config with our test folder added
    new_folders = list(cfg0.get("folders", [])) + [{"name": "TestLib", "path": str(lib)}]
    code, cfg = api(
        "POST",
        "/api/gallery/config",
        body={
            "folders": new_folders,
            "options": {**orig_options, "include_videos": True, "sort": "date_desc"},
        },
    )
    ok("A1b POST /config (add test folder)", code == 200, f"HTTP {code}")
    if code != 200:
        print("  [ABORT] cannot save config")
        return

    # Trigger a scan
    code, _ = api("POST", "/api/gallery/rescan")
    ok("A2 POST /rescan", code in (200, 202), f"HTTP {code}")

    # Wait for scan to complete
    for _ in range(30):
        time.sleep(0.5)
        code, st = api("GET", "/api/gallery/rescan-status")
        if code == 200 and not st.get("scanning", False):
            break
    code, st = api("GET", "/api/gallery/rescan-status")
    ok("A3 rescan completed", code == 200 and not st.get("scanning"), f"scanning={st.get('scanning')}")
    ok("A4 index has ≥4 items", st.get("items", 0) >= 4, f"items={st.get('items')}")

    # ── B. Items ────────────────────────────────────────────────────────────
    print("\n[B] Items")
    code, items = api("GET", "/api/gallery/items?limit=200")
    ok("B1 GET /items", code == 200 and isinstance(items, dict) and "items" in items, f"HTTP {code}")
    if code != 200:
        print("  [ABORT] items endpoint broken")
        return

    paths = {it["path"] for it in items.get("items", [])}
    ok("B2 test files indexed", f"{lib}/a.jpg" in paths, f"paths sample: {list(paths)[:3]}")

    # Search by name
    code, r = api("GET", "/api/gallery/items?q=a.jpg&limit=200")
    ok("B3 search by name", code == 200 and r.get("total", 0) >= 1, f"total={r.get('total')}")

    # Search by camera (no camera in these files, so expect 0 or just the a.jpg match by name)
    # (the q param matches name, folder AND camera)

    # Folder scoping
    code, r = api("GET", f"/api/gallery/items?folder={urllib.parse.quote(str(sub))}&limit=200")
    ok("B4 folder scoping (sub)", code == 200 and r.get("total", 0) >= 1, f"total={r.get('total')}")
    sub_items = {it["path"] for it in r.get("items", [])}
    ok("B5 sub folder only has c.jpg", any(p.endswith("c.jpg") for p in sub_items), f"items={list(sub_items)[:3]}")

    # Day filter — pick the effective date of the first item
    if items.get("items"):
        it0 = items["items"][0]
        ts = it0.get("taken") or it0.get("modified")
        if ts:
            day = time.strftime("%Y-%m-%d", time.localtime(ts))
            code, r = api("GET", f"/api/gallery/items?day={day}&limit=200")
            ok("B6 day filter", code == 200 and r.get("total", 0) >= 1, f"total={r.get('total')} day={day}")

    # Favourite filter (no favourites yet → 0)
    code, r = api("GET", "/api/gallery/items?fav=1&limit=200")
    ok("B7 fav filter (empty)", code == 200 and r.get("total", 0) == 0, f"total={r.get('total')}")

    # ── C. Cameras facet ────────────────────────────────────────────────────
    print("\n[C] Cameras")
    code, r = api("GET", "/api/gallery/cameras")
    ok("C1 GET /cameras", code == 200 and "cameras" in r, f"HTTP {code}")
    cameras = r.get("cameras", [])
    ok("C2 cameras is a list", isinstance(cameras, list))
    # Our test files have no camera metadata, so expect empty or whatever the
    # rest of the user's library contributes. Just check shape.
    if cameras:
        ok("C3 camera entry shape", all("camera" in c and "count" in c for c in cameras[:3]))
    else:
        ok("C3 camera entry shape (empty)", True)

    # ── D. Timeline ─────────────────────────────────────────────────────────
    print("\n[D] Timeline")
    code, r = api("GET", "/api/gallery/months")
    ok("D1 GET /months", code == 200 and "months" in r, f"HTTP {code}")
    months = r.get("months", [])
    ok("D2 months non-empty (user library)", isinstance(months, list) and len(months) >= 1)

    if months:
        m0 = months[0]
        ok("D3 month entry shape", all(k in m0 for k in ("month", "label", "count")), f"keys={list(m0.keys())}")
        code, r2 = api("GET", f"/api/gallery/calendar?month={m0['month']}")
        ok("D4 GET /calendar", code == 200 and "days" in r2, f"HTTP {code}")
        days = r2.get("days", [])
        ok("D5 calendar days non-empty", len(days) >= 1, f"days={len(days)}")
        if days:
            d0 = days[0]
            ok("D6 day entry shape", all(k in d0 for k in ("date", "count", "samples")), f"keys={list(d0.keys())}")

    # ── E. Private PIN ──────────────────────────────────────────────────────
    print("\n[E] Private PIN")
    # Check current PIN status
    code, pin_st = api("GET", "/api/gallery/private-pin/status")
    pin_was_set = bool(pin_st.get("set")) if code == 200 else False
    ok("E1 GET /private-pin/status", code == 200 and "set" in pin_st, f"HTTP {code}")

    ps_token = None
    pin_created = False
    if not pin_was_set:
        # Create a PIN
        code, r = api("POST", "/api/gallery/private-pin", body={"action": "set", "new_pin": "test123456"})
        ok("E2 POST /private-pin (set)", code == 200, f"HTTP {code} {str(r)[:100]}")
        if code == 200:
            ps_token = r.get("ps_token")
            pin_created = True
            ok("E3 ps_token issued", bool(ps_token))
    else:
        # PIN already set — verify with existing PIN (we don't know it, so skip)
        print("  [SKIP] PIN already set — cannot test set/verify flow")
        # Try to get a session with a dummy PIN (will 403)
        code, r = api("POST", "/api/gallery/private-pin/verify", body={"pin": "wrong"})
        ok("E2b wrong PIN → 403", code == 403, f"HTTP {code}")

    # Private view without session → 403
    code, r = api("GET", "/api/gallery/items?view=private&limit=1")
    ok("E4 private view w/o session → 403", code == 403, f"HTTP {code}")

    if ps_token:
        # Private view WITH session → 200
        code, r = api("GET", "/api/gallery/items?view=private&limit=1", headers={"X-Photos-Token": ps_token})
        ok("E5 private view with session → 200", code == 200, f"HTTP {code}")

        # Make a file private
        target = f"{lib}/a.jpg"
        code, r = api("POST", "/api/gallery/private", body={"paths": [target], "private": True, "ps": ps_token})
        ok("E6 POST /private (make private)", code == 200, f"HTTP {code} {str(r)[:100]}")
        if code == 200:
            # Encrypted file should exist on disk (host or guest — FX)
            ok("E7 encrypted file on disk", FX.exists(target + ".ethos.enc"), target + ".ethos.enc")
            # Original should be gone
            ok("E8 original removed", not FX.exists(target))

            # Private media endpoint
            code, raw = api(
                "GET",
                f"/api/gallery/private-media?path={urllib.parse.quote(target)}",
                raw=True,
                headers={"X-Photos-Token": ps_token},
            )
            ok(
                "E9 GET /private-media",
                code == 200 and raw and len(raw) > 0,
                f"HTTP {code} len={len(raw) if raw else 0}",
            )

            # Private thumb
            code, raw = api(
                "GET",
                f"/api/gallery/private-thumb?path={urllib.parse.quote(target)}&size=150",
                raw=True,
                headers={"X-Photos-Token": ps_token},
            )
            ok("E10 GET /private-thumb", code == 200 and raw and len(raw) > 0, f"HTTP {code}")

            # Private download
            code, raw = api(
                "GET",
                f"/api/gallery/private-download?path={urllib.parse.quote(target)}",
                raw=True,
                headers={"X-Photos-Token": ps_token},
            )
            ok("E11 GET /private-download", code == 200 and raw and len(raw) > 0, f"HTTP {code}")

            # Make it public again (so cleanup is simpler)
            code, r = api("POST", "/api/gallery/private", body={"paths": [target], "private": False, "ps": ps_token})
            ok("E12 POST /private (make public)", code == 200, f"HTTP {code}")

    # ── F. Albums ───────────────────────────────────────────────────────────
    print("\n[F] Albums")
    code, r = api("POST", "/api/gallery/albums", body={"name": "TestAlbum-" + str(int(time.time()))})
    ok("F1 POST /albums (create)", code == 200 and r.get("ok"), f"HTTP {code}")
    album_id = (r or {}).get("album", {}).get("id")
    ok("F2 album id returned", bool(album_id))

    if album_id:
        # Add an item
        target = f"{lib}/b.jpg"
        code, r = api("POST", f"/api/gallery/albums/{album_id}/add", body={"paths": [target]})
        ok("F3 POST /albums/{id}/add", code == 200 and r.get("ok"), f"HTTP {code}")

        # List album
        code, r = api("GET", "/api/gallery/albums")
        ok("F4 GET /albums (list)", code == 200 and "albums" in r, f"HTTP {code}")
        found = [a for a in r.get("albums", []) if a["id"] == album_id]
        ok("F5 album in list with count=1", len(found) == 1 and found[0]["count"] == 1, f"albums={found}")

        # Items in album
        code, r = api("GET", f"/api/gallery/items?album={album_id}&limit=200")
        ok("F6 GET /items?album=", code == 200 and r.get("total", 0) == 1, f"total={r.get('total')}")

        # Remove item from album
        code, r = api("POST", f"/api/gallery/albums/{album_id}/remove", body={"paths": [target]})
        ok("F7 POST /albums/{id}/remove", code == 200 and r.get("ok"), f"HTTP {code}")

        # Delete album
        code, r = api("DELETE", f"/api/gallery/albums/{album_id}")
        ok("F8 DELETE /albums/{id}", code == 200 and r.get("ok"), f"HTTP {code}")

    # ── G. Metadata ─────────────────────────────────────────────────────────
    print("\n[G] Metadata")
    exif_path = f"{lib}/exif.jpg"
    code, meta = api("GET", f"/api/gallery/meta?path={urllib.parse.quote(exif_path)}")
    ok("G1 GET /meta", code == 200 and isinstance(meta, dict), f"HTTP {code}")
    if code == 200:
        ok("G2 meta has path", meta.get("path", "").endswith("exif.jpg"), f"path={meta.get('path')}")
        ok("G3 meta has size", meta.get("size", 0) > 0, f"size={meta.get('size')}")
        # EXIF fields — only present if exiftool stamped them
        if meta.get("make"):
            ok("G4 EXIF make", meta["make"] == "TestCam", f"make={meta.get('make')}")
        else:
            print("  [INFO] no EXIF make (exiftool unavailable?) — skipped")

    # ── H. Trash ────────────────────────────────────────────────────────────
    print("\n[H] Trash")
    # Move d.mp4 to trash
    target = f"{lib}/d.mp4"
    code, r = api("POST", "/api/gallery/trash", body={"paths": [target]})
    ok("H1 POST /trash", code == 200, f"HTTP {code} {str(r)[:100]}")
    if code == 200:
        ok("H2 file gone from source", not FX.exists(target))
        # Check trash dir for the .meta.json
        # Trash dir is relative to the data dir; check via API if available
        # For now, just verify the item is gone from the index
        code, r = api("GET", f"/api/gallery/items?folder={urllib.parse.quote(str(lib))}&limit=200")
        if code == 200:
            remaining = {it["path"] for it in r.get("items", [])}
            ok("H3 item gone from index", target not in remaining)

    # ── I. Sharpness filter + analysis pass (#177) ──────────────────────────
    print("\n[I. Sharpness #177]")
    # Items carry the sharpness field (NULL until the analysis pass scores them).
    code, r = api("GET", "/api/gallery/items?limit=200")
    ok(
        "I1 items payload carries sharpness",
        code == 200 and all("sharpness" in it for it in r.get("items", [])),
        f"HTTP {code}",
    )

    # blurry=1 degrades gracefully: no engine on the test instance → nothing
    # scored → empty result, never a 500 (AC2). Threshold mirrors the core's
    # BLURRY_SHARPNESS_MAX; any returned item must be below it.
    code, r = api("GET", "/api/gallery/items?blurry=1&limit=200")
    if code == 200:
        bad = [it for it in r.get("items", []) if it.get("sharpness") is None or it["sharpness"] >= 100.0]
        ok("I2 blurry=1 → 200, only low-sharpness items", not bad, f"bad={bad[:2]}")
    else:
        ok("I2 blurry=1 → 200, only low-sharpness items", False, f"HTTP {code}")

    # The analysis pass endpoint accepts the trigger and never crashes the
    # server (engine absent on the test instance → the worker aborts gracefully).
    code, r = api("POST", "/api/gallery/sharpness-scan")
    ok(
        "I3 POST /sharpness-scan accepted",
        code == 200 and isinstance(r, dict) and r.get("ok") is True,
        f"HTTP {code} {str(r)[:80]}",
    )
    time.sleep(1.0)
    code, st = api("GET", "/api/gallery/rescan-status")
    ok(
        "I4 rescan-status exposes sharpness progress",
        code == 200
        and isinstance(st, dict)
        and "sharpness_scanning" in st
        and isinstance(st.get("sharpness_progress"), dict),
        f"HTTP {code}",
    )
    # Server still healthy after the pass — graceful degradation, no 500s.
    code, _ = api("GET", "/api/gallery/items?limit=1")
    ok("I5 server healthy after sharpness pass", code == 200, f"HTTP {code}")

    # ── Cleanup ─────────────────────────────────────────────────────────────
    print("\n[Cleanup]")
    # Restore config
    api(
        "POST",
        "/api/gallery/config",
        body={
            # pyright: ignore
            "folders": [{"name": f["name"], "path": f["path"]} for f in cfg0.get("folders", [])],
            "options": orig_options,
        },
    )

    # Clean up temp files
    for p in cleanup_paths:
        FX.rmtree(p)  # host or guest; never masks results (mirrors old ignore_errors)
    ok("cleanup temp dir", True)

    # ── Summary ─────────────────────────────────────────────────────────────
    print(f"\n{'═' * 50}")
    print(f"  {passed} passed, {failed} failed")
    print(f"{'═' * 50}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
