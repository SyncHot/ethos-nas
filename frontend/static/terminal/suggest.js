// EthOS Terminal PWA — zsh-style suggestion model (pure module, no DOM).
//
// Tracks the shell input line from keystrokes, extracts the token being typed
// and turns backend completion suggestions (POST /api/terminal/complete,
// docs/terminal-pwa.md) into bytes to send to the PTY. Used by ./terminal.js
// and exercised in tests/test_terminal_pwa.py without xterm.

/**
 * Apply a chunk of terminal input to the tracked readline buffer.
 * Only the simple editing keys are modelled: printable characters append,
 * DEL/BACKSPACE removes the last character, Ctrl+U / Ctrl+C clear the line,
 * Enter submits (and clears) it. Other control bytes are ignored.
 *
 * @param {string} line
 * @param {string} data
 * @returns {string}
 */
export function applyInput(line, data) {
    let out = String(line ?? '');
    for (const ch of String(data ?? '')) {
        if (ch === '\r' || ch === '\n') out = '';
        else if (ch === '\x7f' || ch === '\b') out = out.slice(0, -1);
        else if (ch === '\x15' || ch === '\x03') out = '';
        else if (ch === '\t' || ch < ' ') continue;
        else out += ch;
    }
    return out;
}

/**
 * The word under the end of the line plus the context needed to decide
 * whether it is a command name (PATH completion) or an argument (paths).
 *
 * @param {string} line
 * @returns {{word: string, start: number, before: string, commandPosition: boolean}}
 */
export function currentToken(line) {
    const text = String(line ?? '');
    let start = text.length;
    while (start > 0) {
        const ch = text[start - 1];
        if (ch === ' ' || ch === '\t') break;
        start -= 1;
    }
    const word = text.slice(start);
    const before = text.slice(0, start).trim();
    const commandPosition = before === '' || /(?:\|\||&&|[|&;(`])$/.test(before);
    return { word, start, before, commandPosition };
}

/**
 * Bytes to send to the PTY to accept one suggestion.
 *
 * `replace: 'line'` (command history) clears the readline buffer with Ctrl+U
 * and types the full command; `replace: 'word'` (paths, commands) erases the
 * current token with backspaces and types the completion.
 *
 * @param {{value: string, replace?: string}} suggestion
 * @param {string} line
 * @returns {string}
 */
export function inputBytesFor(suggestion, line) {
    if (!suggestion || typeof suggestion.value !== 'string') return '';
    if (suggestion.replace === 'line') return `\x15${suggestion.value}`;
    const { word } = currentToken(line);
    const erase = word ? '\x7f'.repeat(word.length) : '';
    return `${erase}${suggestion.value}`;
}

/**
 * The input line after accepting a suggestion (keeps the tracker in sync
 * with what the PTY will echo once the bytes are sent).
 *
 * @param {string} line
 * @param {{value: string, replace?: string}} suggestion
 * @returns {string}
 */
export function lineAfterSuggestion(line, suggestion) {
    const text = String(line ?? '');
    if (!suggestion || typeof suggestion.value !== 'string') return text;
    if (suggestion.replace === 'line') return suggestion.value;
    const { start } = currentToken(text);
    return `${text.slice(0, start)}${suggestion.value}`;
}

/**
 * Stateful wrapper around applyInput: also reports submits and marks the
 * model "dirty" when readline did something we cannot mirror (arrow keys,
 * history recall, bash Tab completion) — suggestions stay off until the next
 * Enter or explicit reset.
 */
export function createInputTracker() {
    let line = '';
    let dirty = false;
    return {
        /**
         * @param {string} data
         * @returns {{line: string, submitted: string|null, dirty: boolean}}
         */
        feed(data) {
            const text = String(data ?? '');
            const isSubmit = text.includes('\r') || text.includes('\n');
            const submitted = isSubmit ? line : null;
            line = applyInput(line, text);
            if (isSubmit) dirty = false;
            else if (text.includes('\x1b') || text.includes('\t')) dirty = true;
            return { line, submitted, dirty };
        },
        get line() { return line; },
        get dirty() { return dirty; },
        setLine(value) {
            line = String(value ?? '');
            dirty = false;
        },
        reset() {
            line = '';
            dirty = false;
        },
    };
}
