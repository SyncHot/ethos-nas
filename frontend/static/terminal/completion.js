// EthOS Terminal PWA — command-finished detection (pure module, no DOM).
//
// The backend injects PROMPT_COMMAND into bash sessions (backend/routers/
// terminal.py::_build_env), so after every command the shell emits an
// invisible OSC marker: ESC ] ethos-done;<exit-code> BEL. This module scans
// the PTY output stream for that marker — across chunk boundaries, with a
// bounded scan buffer — and reports completions that ran longer than the
// configured threshold since the last Enter keystroke.
//
// Timing rationale (docs/terminal-pwa.md): prompt-to-marker would count idle
// time at the prompt and fire false alerts, so elapsed is measured from the
// last Enter (term.onData containing \r or \n) to the marker. Exit 130
// (SIGINT — the user interrupted) never alerts.

const MARKER_RE = /\x1b\]ethos-done;(\d+)\x07/;
const SCAN_BUFFER_MAX = 4096;   // trim threshold …
const SCAN_BUFFER_TAIL = 512;   // … keep this much tail (markers are ~20 bytes)

/**
 * Create a completion watcher.
 *
 * @param {Object} options
 * @param {number} [options.thresholdMs=30000] alert when elapsed >= threshold
 *        (Infinity disables alerts — the "off" setting)
 * @param {(info: {exitCode: number, elapsedMs: number}) => void} options.onDone
 * @returns {{feed: (text: string) => void, noteEnter: () => void,
 *            setThreshold: (ms: number) => void, reset: () => void}}
 */
export function createCompletionWatcher({ thresholdMs = 30000, onDone } = {}) {
    let scanBuf = '';
    let lastEnterAt = 0;
    let threshold = thresholdMs;

    /** Feed a chunk of PTY output (already decoded to a string). */
    function feed(text) {
        if (!text) return;
        scanBuf += text;
        if (scanBuf.length > SCAN_BUFFER_MAX) scanBuf = scanBuf.slice(-SCAN_BUFFER_TAIL);
        let match;
        // Non-global regex: each exec finds the first marker in the current
        // buffer; slicing past the match guarantees termination.
        while ((match = MARKER_RE.exec(scanBuf)) !== null) {
            const exitCode = Number(match[1]);
            const now = Date.now();
            const elapsedMs = lastEnterAt ? now - lastEnterAt : 0;
            scanBuf = scanBuf.slice(match.index + match[0].length);
            // One alert per command line: `a; b` emits two markers but only
            // the first can carry the Enter-to-marker elapsed time.
            lastEnterAt = 0;
            if (exitCode === 130) continue;          // Ctrl+C — interruption, not a completion
            if (!elapsedMs || elapsedMs < threshold) continue;
            try {
                onDone({ exitCode, elapsedMs });
            } catch {
                // A broken alert handler must never kill the terminal stream.
            }
        }
    }

    /** Record an Enter keystroke (the command start reference point). */
    function noteEnter() {
        lastEnterAt = Date.now();
    }

    function setThreshold(ms) {
        threshold = Number.isFinite(ms) ? ms : Infinity;
    }

    /** Drop all state (new session / target switch). */
    function reset() {
        scanBuf = '';
        lastEnterAt = 0;
    }

    return { feed, noteEnter, setThreshold, reset };
}