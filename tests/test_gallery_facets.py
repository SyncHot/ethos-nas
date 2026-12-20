#!/usr/bin/env python3
"""Unit tests — Gallery facets service (#193, slice 2/3 of #22).

Pure-function coverage of `backend/services/gallery_facets.py`: the filter /
sort helpers and the facet computations extracted from the gallery router.
No server, no data dir — every function is exercised with synthetic items so
the extraction is provably behaviour-preserving at unit level (the E2E half
lives in tests/test_gallery.py / test_gallery_tags.py / test_gallery_geo.py).

Covers:
  A. _filter_items — recursive folder scope, q matches name/folder/camera.
  B. _eff_date — taken → modified fallback, malformed values coerce to 0.0.
  C. _sort_items — all sort modes, stable name tie-break.
  D. _scoped_items — private split, folder filter, video toggle.
  E. _month_key_local / _day_range_local — local-time keys, bad input → no filter.
  F. _apply_view_filters — camera/fav/album (injected lookup), unknown album 404.
  G. _apply_tail_filters — tag + blurry + day chain.
  H. _blurry_filter — cutoff boundary, unscored/corrupt never match.
  I. _compute_months / _compute_cameras / _compute_calendar / _compute_geo.
  J. _top_folders — root children, drill-down base, '.' direct-media entry.

Run:  .venv/bin/python tests/test_gallery_facets.py
"""

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from backend.services import gallery_private, photos_ml_service  # noqa: E402
from backend.services import gallery_facets as gf  # noqa: E402

passed = 0
failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
    else:
        failed += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _item(path, name=None, folder="/lib", taken=None, modified=1000.0, **extra):
    it = {
        "path": path,
        "name": name or Path(path).name,
        "folder": folder,
        "type": "image",
        "taken": taken,
        "modified": modified,
        "size": 100,
    }
    it.update(extra)
    return it


def _ts(year, month, day, hour=12):
    return datetime(year, month, day, hour).timestamp()


def main():
    # ── A. _filter_items ────────────────────────────────────────────────────
    items = [
        _item("/lib/a.jpg", folder="/lib"),
        _item("/lib/sub/b.jpg", folder="/lib/sub"),
        _item("/other/c.jpg", folder="/other", camera="NIKON Z 6"),
    ]
    check("filter: no folder/q keeps everything", len(gf._filter_items(items, "", "")) == 3)
    scoped = gf._filter_items(items, "/lib", "")
    check("filter: folder scope is recursive", {it["path"] for it in scoped} == {"/lib/a.jpg", "/lib/sub/b.jpg"})
    check(
        "filter: q matches name",
        [it["path"] for it in gf._filter_items(items, "", "b.jpg")] == ["/lib/sub/b.jpg"],
    )
    check(
        "filter: q matches camera make/model (P0.9)",
        [it["path"] for it in gf._filter_items(items, "", "nikon")] == ["/other/c.jpg"],
    )
    check("filter: q matches folder path", len(gf._filter_items(items, "", "/other")) == 1)

    # ── B. _eff_date ────────────────────────────────────────────────────────
    check("eff_date: taken wins over modified", gf._eff_date(_item("/x", taken=5.0, modified=9.0)) == 5.0)
    check("eff_date: modified fallback", gf._eff_date(_item("/x", taken=None, modified=7.0)) == 7.0)
    check("eff_date: malformed values coerce to 0.0", gf._eff_date({"taken": "bad", "modified": "worse"}) == 0.0)
    check("eff_date: missing dates → 0.0", gf._eff_date({"path": "/x"}) == 0.0)

    # ── C. _sort_items ──────────────────────────────────────────────────────
    a = _item("/a.jpg", taken=_ts(2024, 1, 1))
    b = _item("/b.jpg", taken=_ts(2024, 6, 1))
    c = _item("/c.jpg", taken=_ts(2024, 3, 1))
    check(
        "sort: date_desc",
        [it["path"] for it in gf._sort_items([a, b, c], "date_desc")] == ["/b.jpg", "/c.jpg", "/a.jpg"],
    )
    check(
        "sort: date_asc", [it["path"] for it in gf._sort_items([a, b, c], "date_asc")] == ["/a.jpg", "/c.jpg", "/b.jpg"]
    )
    check(
        "sort: name_asc", [it["path"] for it in gf._sort_items([c, a, b], "name_asc")] == ["/a.jpg", "/b.jpg", "/c.jpg"]
    )
    sized = [_item("/s.jpg", size=10), _item("/b.jpg", size=99), _item("/m.jpg", size=50)]
    check(
        "sort: size_desc", [it["path"] for it in gf._sort_items(sized, "size_desc")] == ["/b.jpg", "/m.jpg", "/s.jpg"]
    )
    check("sort: unknown mode → modified desc", len(gf._sort_items([a, b], "nonsense")) == 2)
    tie1 = _item("/t1.jpg", taken=_ts(2024, 1, 1))
    tie2 = _item("/t2.jpg", taken=_ts(2024, 1, 1))
    ordered = gf._sort_items([tie2, tie1], "date_desc")
    check("sort: equal dates tie-break by name", [it["path"] for it in ordered] == ["/t1.jpg", "/t2.jpg"])

    # ── D. _scoped_items ────────────────────────────────────────────────────
    mixed = [
        _item("/lib/pub.jpg", folder="/lib"),
        _item("/lib/priv.jpg", folder="/lib", private=True),
        _item("/lib/clip.mp4", folder="/lib", type="video"),
        _item("/lib/sub/deep.jpg", folder="/lib/sub"),
    ]
    normal = gf._scoped_items(mixed, "", view_private=False, include_videos=True)
    check("scoped: normal view hides private", all(not it.get("private") for it in normal))
    priv = gf._scoped_items(mixed, "", view_private=True, include_videos=True)
    check("scoped: private view only private", [it["path"] for it in priv] == ["/lib/priv.jpg"])
    novid = gf._scoped_items(mixed, "", view_private=False, include_videos=False)
    check("scoped: include_videos=False drops videos", all(it["type"] == "image" for it in novid))
    deep = gf._scoped_items(mixed, "/lib", view_private=False, include_videos=True)
    check(
        "scoped: folder filter recursive",
        {it["path"] for it in deep} == {"/lib/pub.jpg", "/lib/clip.mp4", "/lib/sub/deep.jpg"},
    )

    # ── E. month/day keys ───────────────────────────────────────────────────
    check("month_key: local-time YYYY-MM", gf._month_key_local(_ts(2024, 3, 15)) == "2024-03")
    check("month_key: 0/None → 1970-01", gf._month_key_local(0.0) == datetime.fromtimestamp(0.0).strftime("%Y-%m"))
    start, end = gf._day_range_local("2024-05-17")
    check(
        "day_range: valid day → 24h window",
        start is not None and end is not None and end - start == 86400 and datetime.fromtimestamp(start).day == 17,
    )
    check("day_range: empty → no filter", gf._day_range_local("") == (None, None))
    check("day_range: garbage → no filter", gf._day_range_local("not-a-day") == (None, None))

    # ── F. _apply_view_filters ──────────────────────────────────────────────
    vids = [
        _item("/lib/nikon1.jpg", camera="NIKON Z 6"),
        _item("/lib/canon.jpg", camera="Canon R5"),
        _item("/lib/fav.jpg", camera="Canon R5", favorite=True),
    ]
    check(
        "view_filters: camera exact, case-insensitive",
        [it["path"] for it in gf._apply_view_filters(vids, camera=" canon r5 ")] == ["/lib/canon.jpg", "/lib/fav.jpg"],
    )
    check("view_filters: fav only", [it["path"] for it in gf._apply_view_filters(vids, fav=True)] == ["/lib/fav.jpg"])
    albums = {"al1": {"id": "al1", "paths": ["/lib/nikon1.jpg", "/lib/canon.jpg"]}}
    res = gf._apply_view_filters(
        vids, album_id="al1", find_album=lambda i: albums.get(i), album_paths=lambda i: set(albums[i]["paths"])
    )
    check(
        "view_filters: album scoping via injected lookup",
        {it["path"] for it in res} == {"/lib/nikon1.jpg", "/lib/canon.jpg"},
    )
    try:
        gf._apply_view_filters(vids, album_id="nope", find_album=lambda i: None)
        check("view_filters: unknown album → 404", False, "no exception raised")
    except HTTPException as exc:
        check("view_filters: unknown album → 404", exc.status_code == 404 and exc.detail == "unknown album")

    # ── G/H. tail filters (tag + blurry) ────────────────────────────────────
    tagged = [
        _item("/lib/one.jpg", sharpness=10.0),
        _item("/lib/two.jpg", sharpness=500.0),
        _item("/lib/three.jpg"),  # unscored
    ]
    orig_tagged_paths = photos_ml_service.tagged_paths
    try:
        photos_ml_service.tagged_paths = lambda username, tag: {"/lib/two.jpg"}
        check(
            "tail: tag filter keeps tagged paths",
            [it["path"] for it in gf._apply_tail_filters(tagged, caller="u", tag="sunset", blurry=False, day="")]
            == ["/lib/two.jpg"],
        )
        check(
            "tail: empty tag is a no-op",
            len(gf._apply_tail_filters(tagged, caller="u", tag="", blurry=False, day="")) == 3,
        )
    finally:
        photos_ml_service.tagged_paths = orig_tagged_paths

    blurry_items = [
        _item("/lib/low.jpg", sharpness=gf.BLURRY_SHARPNESS_MAX - 0.1),
        _item("/lib/at.jpg", sharpness=gf.BLURRY_SHARPNESS_MAX),
        _item("/lib/none.jpg"),
        _item("/lib/corrupt.jpg", sharpness="abc"),
    ]
    check(
        "blurry: only scores below cutoff match",
        [it["path"] for it in gf._blurry_filter(blurry_items)] == ["/lib/low.jpg"],
    )

    day_items = [
        _item("/lib/morning.jpg", taken=_ts(2024, 5, 17, 8)),
        _item("/lib/other.jpg", taken=_ts(2024, 5, 18, 8)),
    ]
    check(
        "tail: day filter uses effective date",
        [it["path"] for it in gf._apply_tail_filters(day_items, caller="u", tag="", blurry=False, day="2024-05-17")]
        == ["/lib/morning.jpg"],
    )

    # ── I. facet computations ───────────────────────────────────────────────
    months_in = [
        _item("/lib/jan1.jpg", taken=_ts(2024, 1, 5)),
        _item("/lib/jan2.mp4", taken=_ts(2024, 1, 6), type="video"),
        _item("/lib/mar1.jpg", taken=_ts(2024, 3, 1)),
    ]
    months = gf._compute_months(months_in)["months"]
    check("months: newest first", [m["month"] for m in months] == ["2024-03", "2024-01"])
    jan = months[1]
    check("months: counts + video split", jan["count"] == 2 and jan["videos"] == 1 and jan["images"] == 1)
    check("months: label matches strftime", jan["label"] == datetime(2024, 1, 1).strftime("%B %Y"))

    cams_in = [
        _item("/lib/1.jpg", camera="Canon R5"),
        _item("/lib/2.jpg", camera="Canon R5"),
        _item("/lib/3.jpg", camera="NIKON Z 6"),
        _item("/lib/4.jpg", camera=""),
        _item("/lib/5.jpg"),
    ]
    cams = gf._compute_cameras(cams_in)["cameras"]
    check(
        "cameras: counts, empty skipped",
        [(c["camera"], c["count"]) for c in cams] == [("Canon R5", 2), ("NIKON Z 6", 1)],
    )

    cal_in = [_item(f"/lib/d{i}.jpg", taken=_ts(2024, 5, 17, 8 + i)) for i in range(4)] + [
        _item("/lib/out.jpg", taken=_ts(2024, 6, 1))
    ]
    cal = gf._compute_calendar(cal_in, "2024-05")
    check("calendar: month echo + one day", cal["month"] == "2024-05" and len(cal["days"]) == 1)
    day = cal["days"][0]
    check("calendar: count excludes other months", day["date"] == "2024-05-17" and day["count"] == 4)
    check(
        "calendar: samples capped at 3, oldest first",
        len(day["samples"]) == 3 and day["samples"][0]["name"] == "d0.jpg",
    )
    try:
        gf._compute_calendar([], "2024-13")
        check("calendar: bad month → 400", False, "no exception raised")
    except HTTPException as exc:
        check("calendar: bad month → 400", exc.status_code == 400)

    geo_in = [
        _item("/lib/geo1.jpg", taken=_ts(2024, 1, 1), lat=52.0, lon=21.0, modified=5.0),
        _item("/lib/geo2.jpg", taken=_ts(2024, 2, 1), lat=52.1, lon=21.1),
        _item("/lib/nogeo.jpg"),
        _item("/lib/enc" + gallery_private.ENC_SUFFIX, lat=1.0, lon=2.0),
    ]
    geo = gf._compute_geo(geo_in, 10)
    check("geo: only GPS items, encrypted excluded", geo["total"] == 2)
    check(
        "geo: newest first + thumb URL",
        geo["items"][0]["path"] == "/lib/geo2.jpg"
        and geo["items"][0]["thumb"].startswith("/api/files/thumbnail?path="),
    )
    limited = gf._compute_geo(geo_in, 1)
    check("geo: limit caps items but not total", limited["total"] == 2 and len(limited["items"]) == 1)

    # ── J. _top_folders ─────────────────────────────────────────────────────
    chips_in = [
        _item("/lib/top.jpg", folder="/lib"),
        _item("/lib/holidays/a.jpg", folder="/lib/holidays"),
        _item("/lib/holidays/b.jpg", folder="/lib/holidays"),
        _item("/lib/other/c.jpg", folder="/lib/other"),
    ]
    tops = gf._top_folders(chips_in, ["/lib"], "")
    by_name = {t["name"]: t for t in tops}
    check(
        "top_folders: root children with counts",
        by_name.get(".") and by_name["."]["count"] == 1 and by_name["holidays"]["count"] == 2,
    )
    sub = gf._top_folders(chips_in, ["/lib"], "/lib/holidays")
    check("top_folders: drill-down base lists its own media as '.'", len(sub) == 1 and sub[0]["name"] == ".")

    # ── Summary ─────────────────────────────────────────────────────────────
    print(f"\n{'=' * 50}")
    print(f"  {passed} passed, {failed} failed")
    print(f"{'=' * 50}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
