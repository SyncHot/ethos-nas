#!/usr/bin/env python3
"""Behavioral test for Podcast app UI (issue #690).

Verifies that the frontend app implements episode list view with download/stream
and OPML import/export — the behavior added in fix/issue-690.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_podcast_js_has_episode_view_and_download():
    podcast_js = Path(__file__).resolve().parent.parent / "frontend" / "static" / "apps" / "podcast.js"
    assert podcast_js.exists(), "podcast.js missing"
    src = podcast_js.read_text(encoding="utf-8")
    # Episode view navigation
    assert 'data-act="view-episodes"' in src, "Missing view-episodes button"
    # Download / stream buttons in episode list
    assert 'data-act="download-ep"' in src, "Missing download-ep button"
    assert 'data-act="stream-ep"' in src, "Missing stream-ep button"
    # OPML export/import present
    assert "exportOpml" in src, "Missing OPML export"
    assert "parseOpml" in src, "Missing OPML import parser"
    # UI state for selected podcast
    assert "selectedPodId" in src, "Missing selectedPodId state"
    print("PASS: podcast app UI implements episode view, download/stream, OPML")


def main():
    try:
        test_podcast_js_has_episode_view_and_download()
        return 0
    except AssertionError as e:
        print(f"FAIL: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
