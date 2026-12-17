// EthOS NAS — shared clipboard-image paste + drag & drop for the terminals.
// Spec: docs/terminal.md ("Image paste & drop"), docs/terminal-pwa.md.
//
// ONE contract for every core terminal client (web Terminal app, /terminal
// PWA): an image in the clipboard — or dropped onto the terminal — is
// uploaded to POST /api/terminal/paste-image and the returned server-side
// path is inserted into the prompt as if typed. Nothing is ever executed;
// the user presses Enter. The ethos-editor package keeps its own copy of
// this logic (packages cannot import core modules).
//
// Behaviour (ticket #74):
//   * capture phase — xterm's own `paste` handler calls stopPropagation(),
//     so a bubbling listener never fires while the terminal has focus;
//   * text + image in the clipboard → the image wins (screenshots from
//     macOS/Windows/Excel carry both formats);
//   * several images → several paths, one per image, space-separated;
//   * paths with spaces/shell metacharacters are single-quoted (POSIX);
//   * bigger batches report through core/progress.js (no bespoke UI).

import { apiJsonFetch } from './api.js';
import { notify } from './notification-center.js';
import { logError } from './logger.js';
import { startTask } from './progress.js';

/** Above this total size a paste batch reports progress in the task panel. */
const PROGRESS_THRESHOLD_BYTES = 2 * 1024 * 1024;

// Characters that are safe unquoted in POSIX sh (the server-generated names
// are `pasted-<timestamp>[-n].<ext>`, but pane paths can contain anything).
const UNSAFE_PATH = /[^A-Za-z0-9_@%+=:,./-]/;

/**
 * Quote a path for the shell: single-quote it when it contains anything
 * outside the POSIX unreserved set; embedded single quotes use the '\'' idiom.
 * @param {string} path
 * @returns {string}
 */
export function quoteShellPath(path) {
    const text = String(path ?? '');
    if (!text) return "''";
    if (!UNSAFE_PATH.test(text)) return text;
    return `'${text.replace(/'/g, `'\\''`)}'`;
}

/** Every image file in a DataTransfer/ClipboardData (empty list → none). */
export function imageFilesFrom(dataTransfer) {
    return Array.from((dataTransfer && dataTransfer.files) || [])
        .filter((f) => f && typeof f.type === 'string' && f.type.startsWith('image/'));
}

/**
 * Upload image files one by one and return their server-side paths.
 * Sequential on purpose: the backend derives names from a timestamp and a
 * per-directory counter, so parallel uploads of the same size could collide.
 * @param {File[]} files
 * @param {{target: string, sid?: string}} session
 * @returns {Promise<string[]>}
 */
export async function uploadPasteImages(files, session) {
    const paths = [];
    for (const file of files) {
        const body = new FormData();
        body.append('target', session.target);
        body.append('sid', session.sid || '');
        body.append('file', file, file.name || 'pasted-image.png');
        const res = await apiJsonFetch('/api/terminal/paste-image', { method: 'POST', body });
        if (!res || !res.path) throw new Error('paste-image returned no path');
        paths.push(res.path);
    }
    return paths;
}

/**
 * Upload `files`, insert the quoted paths and report through notify/progress.
 * Shared by the paste listener, the drop handler and the PWA's
 * "Paste image" menu button (navigator.clipboard.read() path).
 * @param {File[]} files
 * @param {{target: string, sid?: string, insert: (text: string) => void, appId?: string}} opts
 */
export async function pasteImageFiles(files, opts) {
    if (!files || !files.length) return;
    const totalBytes = files.reduce((n, f) => n + (f.size || 0), 0);
    const track = files.length > 1 || totalBytes > PROGRESS_THRESHOLD_BYTES;
    let task = null;
    if (track) {
        task = startTask({
            appId: opts.appId || 'terminal',
            title: files.length > 1 ? `Pasting ${files.length} images…` : 'Pasting image…',
            total: files.length,
            detail: 'uploading to the NAS',
        });
    }
    try {
        const paths = await uploadPasteImages(files, opts);
        if (task) task.update({ index: files.length, percent: 100, detail: 'inserting path' });
        opts.insert(paths.map(quoteShellPath).join(' '));
        if (task) task.finish('done', { detail: paths.join(' ') });
        notify({
            kind: 'success',
            title: files.length > 1 ? `${files.length} images pasted` : 'Image pasted',
            message: paths.join(' '),
        });
    } catch (err) {
        const detail = err?.detail || err?.message || 'Request failed';
        logError(`Terminal image paste failed: ${detail}`, '', { source: 'browser:terminal-paste-image' });
        if (task) task.finish('failed', { detail });
        notify({ kind: 'error', title: 'Image paste failed', message: detail });
    }
}

/**
 * Attach clipboard-image paste AND drag & drop to a terminal container.
 *
 * @param {HTMLElement} container  the element xterm is opened into
 * @param {{getTarget: () => string, getSid?: () => string,
 *          insert: (text: string) => void, appId?: string}} opts
 *        `insert` receives the (quoted) path(s) and decides how they reach
 *        the PTY — typically `term.focus(); term.paste(text)` guarded by a
 *        disposed-session check.
 */
export function attachImagePaste(container, opts) {
    const session = () => ({ target: opts.getTarget(), sid: opts.getSid ? opts.getSid() : '' });

    // Clipboard paste — CAPTURE phase (see header comment). An image in the
    // clipboard wins over text: preventDefault + stopPropagation keep xterm
    // from also pasting the text/plain part of the same screenshot.
    container.addEventListener('paste', (ev) => {
        const files = imageFilesFrom(ev.clipboardData);
        if (!files.length) return; // no image — let xterm paste the text as usual
        ev.preventDefault();
        ev.stopPropagation();
        pasteImageFiles(files, { ...session(), insert: opts.insert, appId: opts.appId });
    }, true);

    // Drag & drop of image files. dragover must be prevented for `drop` to
    // fire at all; without this the browser navigates to the dropped file.
    container.addEventListener('dragover', (ev) => {
        if (!imageFilesFrom(ev.dataTransfer).length) return;
        ev.preventDefault();
        if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'copy';
    });
    container.addEventListener('drop', (ev) => {
        const files = imageFilesFrom(ev.dataTransfer);
        if (!files.length) return; // not an image drop — leave it alone
        ev.preventDefault();
        ev.stopPropagation();
        pasteImageFiles(files, { ...session(), insert: opts.insert, appId: opts.appId });
    });
}
