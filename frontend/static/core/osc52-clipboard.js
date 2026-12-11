// OSC 52 clipboard tap for the browser terminals (desktop app + /terminal PWA).
//
// Terminal programs inside a PTY cannot touch the OS clipboard directly — they
// write the escape sequence `ESC ] 52 ; c ; <base64> (BEL | ST)` and expect the
// terminal emulator to put the decoded text on the system clipboard. xterm.js
// ignores OSC 52, so e.g. pi's mouse-selection copy flashes its "Copied!" hint
// while nothing ever reaches the browser clipboard (paste elsewhere is empty).
//
// This module taps the PTY data stream (the data still goes to xterm untouched —
// the tap only observes it), extracts complete OSC 52 clipboard writes and puts
// the decoded text into the browser clipboard. Sequences may span WebSocket
// chunks, so `feed()` keeps a small carry buffer for partial sequences.

import { logError } from './logger.js';

// Base64 payloads larger than this are treated as malformed/unterminated and
// dropped instead of buffering forever (pi caps its own writes well below this).
const MAX_PENDING = 4 * 1024 * 1024;

const OSC_START = '\x1b]52;';
const BEL = '\x07';
const ST = '\x1b\\';

/**
 * Write text to the browser clipboard.
 *
 * `navigator.clipboard` only exists in a secure context; the NAS is often plain
 * HTTP on LAN, so fall back to a hidden textarea + `document.execCommand('copy')`,
 * which still works there (deprecated but functional). Returns true on success.
 */
export async function writeClipboardText(text) {
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            return true;
        }
    } catch { /* fall through to the execCommand path */ }
    try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        // Off-screen and non-interactive: never visible, never steal focus.
        ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;pointer-events:none;';
        document.body.append(ta);
        ta.select();
        const ok = document.execCommand('copy');
        ta.remove();
        return ok;
    } catch (err) {
        logError(`OSC 52 clipboard write failed: ${err.message}`, '', { source: 'browser:osc52' });
        return false;
    }
}

/** Decode an OSC 52 base64 payload to UTF-8 text. Returns null when invalid. */
function _decodePayload(b64) {
    try {
        const bin = atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        return new TextDecoder().decode(bytes);
    } catch {
        return null; // malformed base64 — nothing to copy
    }
}

/**
 * Create a stateful OSC 52 stream tap.
 *
 * @param {(text: string) => void} [onCopied] called (after the clipboard write
 *        resolves) with the copied text — for optional UI feedback/logging.
 * @returns {{ feed: (text: string) => void, reset: () => void }}
 *          `feed()` takes decoded PTY text; call `reset()` on reconnect.
 */
export function createOsc52Tap(onCopied) {
    let pending = ''; // tail of the stream that may be an incomplete sequence

    /** Copy one complete OSC 52 body (`c;<base64>`) if it is a clipboard write. */
    const handleBody = (body) => {
        // Only clipboard writes (`c`) are acted on; selection queries (`?`)
        // and other OSC 52 targets are ignored.
        if (!body.startsWith('c;')) return;
        const b64 = body.slice(2);
        if (!b64 || b64 === '?') return;
        const text = _decodePayload(b64);
        if (text === null) {
            logError('OSC 52 clipboard write: malformed base64 payload — ignored', '', { source: 'browser:osc52' });
            return;
        }
        writeClipboardText(text).then((ok) => {
            if (ok && typeof onCopied === 'function') onCopied(text);
        });
    };

    return {
        feed(text) {
            if (!text) return;
            let combined = pending + text;
            pending = '';
            for (;;) {
                const start = combined.indexOf(OSC_START);
                if (start === -1) break;
                const bodyStart = start + OSC_START.length;
                const bel = combined.indexOf(BEL, bodyStart);
                const st = combined.indexOf(ST, bodyStart);
                // Terminator: BEL, or ST (ESC + backslash). `end` is just past it.
                let end;
                if (bel !== -1 && (st === -1 || bel < st)) end = bel + 1;
                else if (st !== -1) end = st + 2;
                else {
                    // Unterminated (or still arriving): carry the tail forward.
                    const tail = combined.slice(start);
                    pending = tail.length > MAX_PENDING ? '' : tail;
                    if (!pending) {
                        logError('OSC 52 clipboard write: oversized unterminated sequence — dropped', '', { source: 'browser:osc52' });
                    }
                    break;
                }
                handleBody(combined.slice(bodyStart, end - (combined[end - 1] === '\\' ? 2 : 1)));
                combined = combined.slice(end);
            }
        },
        reset() { pending = ''; },
    };
}
