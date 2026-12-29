#!/usr/bin/env python3
"""Unit tests for RSS v2 filters: episode matching + quality profile.

Run:  .venv/bin/python tests/test_rss_filters_v2.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.rss_service import matches_v2, _extract_quality, _extract_episode  # noqa: E402

_failures = 0

def check(name, ok, detail=""):
    global _failures
    if not ok:
        _failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def main() -> int:
    print("rss_filters_v2")
    item1 = {"title": "Show.S01E01.1080p.WEB-DL", "link": "", "magnet": ""}
    item2 = {"title": "Show.S02E01.2160p.WEB-DL", "link": "", "magnet": ""}
    item3 = {"title": "Movie.2025.720p", "link": "", "magnet": ""}
    item4 = {"title": "Show.S01E02.480p", "link": "", "magnet": ""}

    # episode extraction
    ep = _extract_episode(item1["title"])
    check("episode extraction S01E01", ep == ("01", "01"), str(ep))

    # quality extraction
    q = _extract_quality(item2["title"])
    check("quality extraction 2160p", q == "2160p", str(q))

    # basic pattern still works
    check("pattern matches S01", matches_v2(item1, r"S01", "", "", []))

    # episode regex filter
    check("episode regex matches S01E", matches_v2(item1, r"Show", "", r"S01E\d+", []))
    check("episode regex rejects S02", not matches_v2(item2, r"Show", "", r"S01E\d+", []))

    # quality profile filter
    check("quality profile accepts 2160p", matches_v2(item2, r"Show", "", "", ["2160p", "1080p"]))
    check("quality profile rejects 720p", not matches_v2(item3, r"Movie", "", "", ["2160p", "1080p"]))
    check("quality profile rejects missing quality", not matches_v2({"title":"NoQuality","link":"","magnet":""}, r"NoQuality", "", "", ["1080p"]))

    # combined
    check("combined episode+quality", matches_v2(item1, r"Show", "", r"S01E\d+", ["1080p"]))
    check("combined fails on quality", not matches_v2(item4, r"Show", "", r"S01E\d+", ["1080p"]))

    print(f"\n{'FAIL' if _failures else 'OK'} — {_failures} failure(s)")
    return 1 if _failures else 0

if __name__ == "__main__":
    sys.exit(main())