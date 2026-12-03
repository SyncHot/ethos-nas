# `tests/reference/` — retired suites kept for reference

None of these files run in `run_tests.py` (it globs `tests/test_*.py`) or in `pytest`
(`python_files = test_*.py`). They are kept because they document behaviour and DOM
hooks that no longer exist in the core.

| File | Was | Superseded by |
|---|---|---|
| `music_playback_legacy.py` | 50-track playback suite driving `[data-music-tab]`, `#musicLibrary`, `#musicSearchInput`, `window.__musicAudio` — removed when the player was rewritten in 2.49 | `tests/test_music_pwa.py` (Playwright, `/music`) |
| `music_desktop_smoke_legacy.py` | Desktop Music window: six tabs, radio catalog, live playback | `tests/qa_package_music.py` (the `ethos-music` package window) |
| `music_desktop_rows_legacy.py` | Hover-reveal ⋮ menu + “add to playlist” in the desktop window | `tests/qa_package_music.py` |

The desktop Music UI moved out of the core into the signed `ethos-music` package
(commit `4957692`), so those suites tested a module (`/static/apps/music.js`) that
the core no longer serves — they had been red ever since and hid real failures.

Delete a file here only when nothing references the behaviour any more, and say which
suite replaced it.
