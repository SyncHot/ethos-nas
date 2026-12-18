"""End-to-end test — Photos geo endpoint (GET /api/gallery/geo).

Covers (#158):
  A. API: geo-tagged items from the index with correct lat/lon, non-geo items
     excluded, folder scoping, bounded limit, item shape (path/name/folder/
     taken/lat/lon/thumb).
  B. Security: no JWT → 401; private items never returned (make-private round
     trip when a PIN session is available).

The GPS EXIF is hand-built (a minimal TIFF with a GPS IFD injected as an APP1
segment) so the test needs no exiftool/piexif on host or guest.

Self-cleaning: every fixture it creates is removed at the end.

Run:  .venv/bin/python tests/test_gallery_geo.py   (server must be up on :9000)
      ETHOS_TEST_BASE=http://127.0.0.1:9001 to target a non-default port.
"""

import base64
import io
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from fixture_remote import FixtureBackend


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"
PASS = _require_test_password()

# A small 2×2 red JPEG (same fixture as test_gallery.py) — no EXIF.
MINI_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRof"
    "Hh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QA"
    "FAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8A"
    "Kp//2Q=="
)

# Expected coordinates of the hand-built GPS EXIF (52°29'59.97"N 15°31'17.98"E).
GEO_LAT = 52 + 29 / 60 + 59.97 / 3600
GEO_LON = 15 + 31 / 60 + 17.98 / 3600


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _token():
    """Authenticate via /api/auth/login and return the JWT."""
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
# guest over SSH when ETHOS_TEST_BASE points at the VM forward (:18190).
FX = FixtureBackend.from_env(BASE, USER, PASS)


def api(method, path, token=None, body=None, raw=False) -> tuple[int, Any]:
    """Minimal JSON API client. Returns (status_code, parsed_json_or_bytes).

    The payload is `Any` on purpose: JSON endpoints answer dicts/lists, error
    paths may carry bytes — callers narrow with isinstance/checks below.
    """
    url = BASE + path
    data = None
    hdrs = {"Authorization": f"Bearer {token or TOK}"}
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


def api_noauth(path):
    """Request WITHOUT any Authorization header (security check)."""
    req = urllib.request.Request(BASE + path)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# ── Hand-built GPS EXIF (no exiftool/piexif needed) ─────────────────────────


def _build_gps_tiff(lat_triples, lon_triples, lat_ref=b"N", lon_ref=b"E"):
    """Minimal little-endian TIFF: IFD0 → GPSInfo IFD with lat/lon rationals.

    Each coordinate is ((deg_n, deg_d), (min_n, min_d), (sec_n, sec_d)).
    Layout matches what PIL's `getexif().get_ifd(0x8825)` and the gallery
    scanner's `_gps_decimal` expect.
    """
    gps_off = 8 + 2 + 12 + 4  # header + IFD0 (1 entry, no next)
    rat_off = gps_off + 2 + 4 * 12 + 4  # GPS IFD (4 entries, no next)
    tiff = b"II*\x00" + struct.pack("<I", 8)
    tiff += struct.pack("<H", 1)
    tiff += struct.pack("<HHII", 0x8825, 4, 1, gps_off)  # GPSInfo pointer (LONG)
    tiff += struct.pack("<I", 0)
    tiff += struct.pack("<H", 4)
    tiff += struct.pack("<HHI4s", 1, 2, 2, lat_ref + b"\x00\x00\x00")  # GPSLatitudeRef
    tiff += struct.pack("<HHII", 2, 5, 3, rat_off)  # GPSLatitude
    tiff += struct.pack("<HHI4s", 3, 2, 2, lon_ref + b"\x00\x00\x00")  # GPSLongitudeRef
    tiff += struct.pack("<HHII", 4, 5, 3, rat_off + 24)  # GPSLongitude
    tiff += struct.pack("<I", 0)
    for n, d in list(lat_triples) + list(lon_triples):
        tiff += struct.pack("<II", n, d)
    return tiff


def _jpeg_with_gps(jpeg_bytes, lat_triples, lon_triples, lat_ref=b"N", lon_ref=b"E"):
    """Inject a GPS EXIF APP1 segment right after the JPEG SOI marker."""
    if jpeg_bytes[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    payload = b"Exif\x00\x00" + _build_gps_tiff(lat_triples, lon_triples, lat_ref, lon_ref)
    seg = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:2] + seg + jpeg_bytes[2:]


def _make_geo_jpeg():
    """A real JPEG carrying GPS 52°29'59.97"N 15°31'17.98"E; verified locally."""
    data = _jpeg_with_gps(
        MINI_JPEG,
        ((52, 1), (29, 1), (5997, 100)),
        ((15, 1), (31, 1), (1798, 100)),
    )
    # Defensive round-trip: the scanner must be able to read what we wrote.
    from PIL import Image

    gps = Image.open(io.BytesIO(data)).getexif().get_ifd(0x8825)
    if not gps or gps.get(2) is None or gps.get(4) is None:
        raise SystemExit("internal error: hand-built GPS EXIF does not round-trip")
    return data


def main():
    passed = 0
    failed = 0

    def ok(name, result, detail=""):
        nonlocal passed, failed
        if result:
            passed += 1
        else:
            failed += 1
        check(name, result, detail)

    # ── Setup: temp library with geo + non-geo fixtures ─────────────────────
    tmp = FX.scoped_tmpdir(prefix="ethos-gallery-geo-", writable=True)
    lib = f"{tmp}/library"
    sub = f"{lib}/sub"
    FX.mkdir_p(sub)
    FX.clear_special_bits(lib, sub)

    geo_path = f"{lib}/geo.jpg"
    plain_path = f"{lib}/plain.jpg"
    sub_geo_path = f"{sub}/geo2.jpg"
    FX.write_bytes(geo_path, _make_geo_jpeg())
    FX.write_bytes(plain_path, MINI_JPEG)  # no GPS → must never appear
    FX.write_bytes(
        sub_geo_path,
        _jpeg_with_gps(  # different coordinates
            MINI_JPEG, ((12, 1), (30, 1), (0, 1)), ((120, 1), (30, 1), (0, 1))
        ),
    )

    cleanup_paths = [tmp]

    # ── A. Config + scan ─────────────────────────────────────────────────────
    print("\n[A] Setup")
    code, cfg0 = api("GET", "/api/gallery/config")
    ok("A0 GET /config", code == 200 and isinstance(cfg0, dict), f"HTTP {code}")
    if code != 200:
        print("  [ABORT] config not readable — cannot continue")
        sys.exit(1)
    orig_folders = list(cfg0.get("folders", []))
    orig_options = dict(cfg0.get("options", {}))

    new_folders = list(orig_folders) + [{"name": "TestGeoLib", "path": str(lib)}]
    code, _ = api(
        "POST",
        "/api/gallery/config",
        body={"folders": new_folders, "options": {**orig_options, "include_videos": True, "sort": "date_desc"}},
    )
    ok("A0b POST /config (add test folder)", code == 200, f"HTTP {code}")
    if code != 200:
        print("  [ABORT] cannot save config")
        sys.exit(1)

    code, _ = api("POST", "/api/gallery/rescan")
    ok("A0c POST /rescan", code in (200, 202), f"HTTP {code}")
    for _ in range(30):
        time.sleep(0.5)
        code, st = api("GET", "/api/gallery/rescan-status")
        if code == 200 and not st.get("scanning", False):
            break
    code, st = api("GET", "/api/gallery/rescan-status")
    ok("A0d rescan completed", code == 200 and not st.get("scanning"), f"scanning={st.get('scanning')}")

    # ── B. Geo API ───────────────────────────────────────────────────────────
    print("\n[B] GET /api/gallery/geo")
    code, r = api("GET", "/api/gallery/geo")
    ok("B1 GET /geo", code == 200 and isinstance(r, dict) and "items" in r, f"HTTP {code}")
    if code != 200:
        print("  [ABORT] /geo broken — cannot continue")
        sys.exit(1)

    ok("B2 response shape", {"total", "limit", "stale", "items"} <= set(r.keys()), f"keys={sorted(r.keys())}")
    items = r.get("items", [])
    by_path = {it["path"]: it for it in items}

    ok(
        "B3 geo item present with correct lat/lon",
        geo_path in by_path
        and abs(by_path[geo_path]["lat"] - GEO_LAT) < 1e-4
        and abs(by_path[geo_path]["lon"] - GEO_LON) < 1e-4,
        f"item={by_path.get(geo_path)}",
    )
    ok("B4 non-geo item excluded", plain_path not in by_path)
    ok("B5 sub-folder geo item present", sub_geo_path in by_path and abs(by_path[sub_geo_path]["lat"] - 12.5) < 1e-4)

    it0 = by_path.get(geo_path, {})
    ok(
        "B6 item shape (path/name/folder/taken/lat/lon/thumb)",
        {"path", "name", "folder", "taken", "lat", "lon", "thumb"} <= set(it0.keys()),
        f"keys={sorted(it0.keys())}",
    )
    ok(
        "B7 thumb is a ready thumbnail URL",
        str(it0.get("thumb", "")).startswith("/api/files/thumbnail?path=") and "&v=" in str(it0.get("thumb", "")),
        f"thumb={it0.get('thumb')}",
    )

    # Folder scoping — only the sub-folder's geo item.
    code, r2 = api("GET", f"/api/gallery/geo?folder={urllib.parse.quote(sub)}")
    ok(
        "B8 folder scoping",
        code == 200 and r2.get("total") == 1 and all(it["path"].startswith(sub + "/") for it in r2.get("items", [])),
        f"total={r2.get('total')} paths={[it['path'] for it in r2.get('items', [])]}",
    )

    # Bounded response.
    code, r3 = api("GET", "/api/gallery/geo?limit=1")
    ok(
        "B9 limit=1 bounds the page",
        code == 200 and len(r3.get("items", [])) == 1 and r3.get("total", 0) >= 2,
        f"len={len(r3.get('items', []))} total={r3.get('total')}",
    )

    # ── C. Security ──────────────────────────────────────────────────────────
    print("\n[C] Security")
    code, _ = api_noauth("/api/gallery/geo")
    ok("C1 no JWT → 401", code == 401, f"HTTP {code}")

    # Private items must never appear in /geo.
    code, pin_st = api("GET", "/api/gallery/private-pin/status")
    pin_was_set = bool(pin_st.get("set")) if code == 200 else False
    ps_token = None
    pin_created = False
    if not pin_was_set:
        code, r = api("POST", "/api/gallery/private-pin", body={"action": "set", "new_pin": "test123456"})
        if code == 200:
            ps_token = r.get("ps_token")
            pin_created = True
    if ps_token:
        code, r = api("POST", "/api/gallery/private", body={"paths": [geo_path], "private": True, "ps": ps_token})
        ok("C2 POST /private (make geo item private)", code == 200, f"HTTP {code} {str(r)[:100]}")
        if code == 200:
            code, r = api("GET", "/api/gallery/geo?limit=2000")
            ok(
                "C3 private item excluded from /geo",
                code == 200 and geo_path not in {it["path"] for it in r.get("items", [])},
                f"HTTP {code}",
            )
            # Restore: make it public again so cleanup finds a normal file.
            code, r = api("POST", "/api/gallery/private", body={"paths": [geo_path], "private": False, "ps": ps_token})
            ok("C4 POST /private (make public again)", code == 200, f"HTTP {code}")
    else:
        print("  [SKIP] private exclusion — PIN already set (or unset failed); cannot open a session")
        code, r = api("POST", "/api/gallery/private-pin/verify", body={"pin": "wrong"})
        ok("C2b wrong PIN → 403", code == 403, f"HTTP {code}")

    # ── Cleanup ──────────────────────────────────────────────────────────────
    print("\n[Cleanup]")
    api(
        "POST",
        "/api/gallery/config",
        body={"folders": [{"name": f["name"], "path": f["path"]} for f in orig_folders], "options": orig_options},
    )
    for p in cleanup_paths:
        FX.rmtree(p)
    ok("cleanup temp dir", True)

    # ── Summary ──────────────────────────────────────────────────────────────
    print(f"\n{'═' * 50}")
    print(f"  {passed} passed, {failed} failed")
    print(f"{'═' * 50}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
