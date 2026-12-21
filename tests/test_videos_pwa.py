#!/usr/bin/env python3
"""Static guards for the Videos PWA download queue (no server needed).

The 2.x download rework replaced the fire-and-forget transfer with a
server-backed queue. These checks keep the contract from silently regressing:
a reload must reconcile with `/api/videos/exports` instead of declaring the
download lost, and the transfer must stream into Cache Storage rather than
buffering a whole film in RAM.
"""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
VIDEOS = ROOT / "frontend" / "static" / "videos"
CSS = ROOT / "frontend" / "static" / "css" / "videos.css"
PAGE = ROOT / "frontend" / "videos.html"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4  # noqa: E731
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def _contrast(fg: str, bg: str) -> float:
    a, b = _lum(fg), _lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _block(text: str, selector: str) -> str:
    """First top-level CSS rule body for `selector` (anchored at line start)."""
    m = re.search(r"^" + re.escape(selector) + r"\s*\{([^}]*)\}", text, re.M)
    return m.group(1) if m else ""


def _token(block: str, name: str) -> str:
    m = re.search(re.escape(name) + r":\s*(#[0-9a-fA-F]{6})\b", block)
    return m.group(1) if m else ""


def main() -> int:
    offline = (VIDEOS / "offline.js").read_text(encoding="utf-8")
    videos = (VIDEOS / "videos.js").read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    page = PAGE.read_text(encoding="utf-8")

    for name in (
        "syncDownloads",
        "queueDownload",
        "pumpDownloads",
        "cancelDownload",
        "retryDownload",
        "initOffline",
        "deleteDownload",
    ):
        check(
            f"offline.js exports {name}",
            f"export async function {name}(" in offline or f"export function {name}(" in offline,
        )

    check(
        "a reload reconciles with the NAS queue",
        "apiFetch('/api/videos/exports')" in offline and "syncDownloads" in offline,
    )
    check("active rows survive a reload", "Interrupted — download it again" not in offline)
    check("stored files free the NAS copy", "/consumed" in offline and "acknowledgeDownload" in offline)
    check("transfer streams into Cache Storage", "pipeThrough" in offline and "cache.put" in offline)
    check("no whole-file Blob buffering", "new Blob(chunks" not in offline and "const chunks = []" not in offline)
    # Resumable transfers: partial bytes live in `?part=<n>` cache entries, the
    # next attempt asks for the remaining Range, and playback only ever sees the
    # assembled `/__media/<id>` key.
    check("resume asks for the remaining range", "Range: `bytes=${done}-`" in offline)
    check(
        "partial bytes are parked per attempt",
        "?part=" in offline and "usableParts(" in offline and "discardParts(" in offline,
    )
    check("parts are assembled into the playable entry", "assembleParts(" in offline and "ReadableStream" in offline)
    check(
        "a reload keeps the downloaded offset",
        "const resumeFrom = Number(row.bytesDone) || 0;" in offline
        and "Resuming from ${formatBytes(resumeFrom)}" in offline,
    )
    check("a transfer that ignores Range starts over cleanly", "res.status === 200 || res.status === 416" in offline)
    check("cancel/delete/retry clean partial entries", offline.count("discardLocalMedia(") >= 3)
    check("a dead NAS copy drops the partial bytes", "'failed', 'cancelled', 'consumed'" in offline)
    check("a stalled transfer stops auto-retrying", "_paused" in offline and "noteAttempt(" in offline)
    check(
        "queueing no longer blocks on a render poll",
        "waitForRender" not in offline and "POLL_TIMEOUT_MS" not in offline,
    )

    check(
        "the page imports the queue helpers",
        "queueDownload" in videos and "syncDownloads" in videos and "pumpDownloads" in videos,
    )
    check(
        "downloads are rendered in stages",
        "Preparing" in videos and "Ready to save" in videos and "On this device" in videos,
    )
    check("default version comes from the server", "/api/videos/download-settings" in videos)
    check(
        "size estimates use the server's bitrate caps",
        "applyDownloadSettings" in videos and "bps[entry.value]" in videos,
    )
    check(
        "the transfer row shows speed and ETA",
        "transferRate" in videos and "transferEta" in videos and "fmtBytes(bps)" in videos,
    )
    check("the old source-quality chip is gone", 'data-q="high"' not in videos and "Source</button>" not in videos)
    check("polling is throttled and visibility-aware", "startDownloadPolling" in videos and "visibilityState" in videos)
    check(
        "multi-select queues many films",
        "downloadSelected" in videos
        and "selectAllVisible" in videos
        and "state.selected" in videos
        and "is-selecting" in videos,
    )
    check("480p is offered in the version pickers", "480p · tiny" in videos)
    check("deleting an active row cancels the NAS job", "cancelDownload(entry.id)" in videos)
    check(
        "progress updates repaint in place (no poster flicker)",
        "updateDownloadsProgress" in videos and "downloadsSignature" in videos,
    )
    check("a finished transfer leaves no global task row", "task.dismiss()" in offline)
    check("a poster is cached as soon as a film is queued", "storePoster(row, row.item" in offline)

    # Parity with the desktop Video Station (2.20): series, subtitles, offline resume.
    check("series are grouped client-side", "function groupShows(" in videos and "function episodesOf(" in videos)
    check("a show view has seasons and a season download", "renderShow(" in videos and "download-season" in videos)
    check(
        "next episode + up-next overlay",
        "function nextEpisodeOf(" in videos and "showUpNext(" in videos and 'id="vd-upnext"' in page,
    )
    check(
        "subtitles attach a <track>",
        "setupSubtitles(" in videos and "createElement('track')" in videos and 'id="vd-sub"' in page,
    )
    check("offline playback uses the stored subtitle", "localSubtitle(entry)" in videos)
    check(
        "playback speed and cast controls",
        'id="vd-speed"' in page and 'id="vd-cast"' in page and "playbackRate" in videos,
    )
    check(
        "local progress is persisted for offline restarts",
        "saveLocalResume(" in offline and "RESUME_STORE" in offline and "saveLocalProgress(" in videos,
    )
    check(
        "offline unlock without a valid token",
        "offlineUnlocked" in videos and "!navigator.onLine && done.length" in videos,
    )
    check("download size is estimated and quota-checked", "estimateSize(" in videos and "quotaAllows(" in videos)
    check("library tabs and My List view", "function tabsHtml(" in videos and "state.tabs === 'mylist'" in videos)

    check("markup has the settings entry", 'id="vd-settings-btn"' in page)
    check(
        "broken downloads resume without a button",
        "export async function autoResumeDownloads" in offline
        and "AUTO_RESUME_TRIES" in offline
        and "autoResumeDownloads()" in videos,
    )
    check(
        "auto resume runs on reconnect, on focus and in the sync poll",
        videos.count("autoResumeDownloads()") >= 3 and "window.addEventListener('online'" in videos,
    )
    check("markup has the download version group", 'id="vd-quality-options"' in page)
    check("markup has the queue summary", 'id="vd-downloads-summary"' in page)
    check(
        "markup has the multi-select bar",
        'id="vd-select-bar"' in page and 'id="vd-select-btn"' in page and 'id="vd-select-download"' in page,
    )
    check("styles define the version choices", ".vd-choice" in css)
    check("styles define the stage labels", '.vd-dl-stage[data-tone="ok"]' in css)
    check("styles define the selection state", ".is-selecting" in css and ".vd-select-bar" in css)

    # .vd-select contrast guard (#266, Videos UI audit F2): selects in the page
    # flow (sort/genre in .vd-tabs) must use theme tokens — the old hardcoded
    # white-on-white measured 1.12:1 in the light theme. Player selects keep the
    # dark overlay styling through the .vd-player-row override.
    base = _block(css, ".vd-select")
    check(
        "flow selects use theme tokens (no hardcoded white)",
        "var(--vd-soft)" in base and "var(--vd-text)" in base and "#fff" not in base,
    )
    overlay = _block(css, ".vd-player-row .vd-select")
    check(
        "player selects keep the dark overlay",
        "rgba(255, 255, 255, 0.14)" in overlay and "#fff" in overlay,
    )
    tokens = (CSS.parent / "tokens.css").read_text(encoding="utf-8")
    light_root = _block(tokens, ":root")
    light_block = _block(tokens, ":root.light")
    light_fg = _token(light_block, "--text-1") or _token(light_root, "--text-1")
    light_bg = _token(light_block, "--surface-1") or _token(light_root, "--surface-1")
    check(
        "light-theme select contrast >= 4.5:1",
        bool(light_fg and light_bg) and _contrast(light_fg, light_bg) >= 4.5,
        f"{light_fg} on {light_bg}",
    )
    dark = _block(css, ":root.dark")
    dark_fg, dark_bg = _token(dark, "--vd-text"), _token(dark, "--vd-soft")
    check(
        "dark-theme select contrast >= 4.5:1",
        bool(dark_fg and dark_bg) and _contrast(dark_fg, dark_bg) >= 4.5,
        f"{dark_fg} on {dark_bg}",
    )

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
