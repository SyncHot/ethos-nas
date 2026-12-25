// EthOS NAS — File Manager clipboard ops + rename/download helpers (extracted
// from apps/files.js, #247). Owns the shared clipboard state (_fmClipboard),
// copy/cut/paste/undo (fmCopySelected/fmCutSelected/fmPaste/fmUndoLastOp), the
// background-op tracker driving the shared task center (_trackFileOp,
// FM_OP_VERBS, _fmReportOpResult) and the rename/download helpers
// (fmRenameSelected/_renameItem/_downloadFile/_copyPathToClipboard). files.js
// re-exports them for app.js, the keyboard handler, files/contextmenu.js,
// files/trash.js, files/video.js and files/preview.js. The import cycle with
// ../files.js is safe: every binding imported from files.js is only read
// inside function bodies, never at module-evaluation time (same pattern as
// files/dnd.js and files/archive.js).
import { apiFetch, readErrorDetail } from '../../core/api.js';
import { addNotification } from '../../core/notification-center.js';
import { startTask } from '../../core/progress.js';
import { showPrompt } from '../../core/modal.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, _fmResolveSelectedPaths,
    _fmSyncActionButtons, fmLoad,
} from '../files.js';

// Standard desktop semantics: Ctrl+C / Ctrl+X in one window can be pasted into
// any other Files window (previously the clipboard lived inside a single
// window's state, so cross-window copy was impossible without drag & drop).
export let _fmClipboard = { op: null, paths: [] };
export function _fmClipboardEmpty() { return !_fmClipboard.op || _fmClipboard.paths.length === 0; }
function _fmClearClipboard() { _fmClipboard = { op: null, paths: [] }; }

// Copy selected items — puts them on the shared clipboard. The actual copy
// happens on Paste (standard file-manager semantics). No duplicate in place.
export function fmCopySelected() { const root = _getActiveFmRoot(); if (!root) return; const state = _getFmStateForRoot(root); if (!state || state.selected.size === 0) return addNotification('No items selected', 'info');
    const paths = _fmResolveSelectedPaths(state, root);
    _fmClipboard = { op: 'copy', paths };
    _fmSyncActionButtons(root, state);
    addNotification(`${paths.length} item(s) copied`, 'success');
}

// Cut selected items — same as copy but marks for move operation on paste
export function fmCutSelected() { const root = _getActiveFmRoot(); if (!root) return; const state = _getFmStateForRoot(root); if (!state || state.selected.size === 0) return addNotification('No items selected', 'info');
    // Store clipboard for paste operation (cut/move mode)
    const paths = _fmResolveSelectedPaths(state, root);
    _fmClipboard = { op: 'cut', paths };
    _fmSyncActionButtons(root, state);
    addNotification(`${paths.length} item(s) cut`, 'success');  // Visual feedback only — actual move happens on paste
}

// Paste from the shared clipboard — dispatches to /api/files/copy or /api/files/move
export function fmPaste() { const root = _getActiveFmRoot(); if (!root) return; const state = _getFmStateForRoot(root); if (!state || _fmClipboardEmpty()) return addNotification('Clipboard is empty', 'info');
    if (state._pasteBusy) return addNotification('A copy/move operation is already in progress', 'warning');
    const op = _fmClipboard.op;
    const sources = [..._fmClipboard.paths];
    const destDir = state.path;
    (async () => { if (await _fmPasteTransfer(op, sources, destDir, root, state)) _fmClearClipboard(); })();
}

// Basename of a source path — mirrors the backend's `os.path.basename(src.rstrip('/'))`
// so failed op details (which carry names, not paths) map back to source paths.
function _fmBaseName(src) { const s = String(src).replace(/\/+$/, ''); return s.split('/').pop() || src; }

/**
 * Run one copy/move batch and report the outcome (#462).
 *
 * Partial success is no longer a bare count: the toast lists the first failed
 * items with their server reason (reuse `_fmDeleteReason`, "+N more" pattern —
 * same shape as `_fmReportOpResult`), and the task row gets a Retry button
 * (`startTask` retry callback, same wiring pattern as the #460 cancel) that
 * re-runs the transfer with ONLY the failed sources. Returns true when the op
 * settled (clipboard may be cleared), false on HTTP/tracking failure.
 */
async function _fmPasteTransfer(op, sources, destDir, root, state) {
    const opLabel = op === 'cut' ? 'Move' : 'Copy';
    const endpoint = op === 'cut' ? '/api/files/move' : '/api/files/copy';
    let failedSources = [];  // filled once the op settles; read by the retry click
    state._pasteBusy = true;
    try {
        // Start the background op, then track it via /api/files/ops/{op_id}
        const resp = await apiFetch(endpoint, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({sources, dest_dir: destDir})
        });
        if (!resp.ok) { addNotification(await readErrorDetail(resp), 'error'); return false; }
        const { op_id } = await resp.json();
        const result = await _trackFileOp(op_id, sources.length, op === 'cut' ? 'move' : 'copy', {
            retry: () => {
                // Retry failed (#462): re-run only the items that did not land.
                if (!failedSources.length || state._pasteBusy) return;
                _fmPasteTransfer(op, failedSources, destDir, root, state);
            },
        });
        if (!result) return false;  // tracking failed — clipboard kept for retry
        const failed = (result.details || []).filter(d => d.status !== 'ok');
        if (result.status === 'cancelled') {
            addNotification(`${opLabel} cancelled — ${result.succeeded} item(s) done`, 'info');
        } else if (failed.length) {
            const byName = new Map(sources.map(s => [_fmBaseName(s), s]));
            failedSources = failed.map(d => byName.get(d.name)).filter(Boolean);
            const reasons = failed.slice(0, 3).map(d => `${d.name}: ${_fmDeleteReason(d)}`).join('; ');
            const more = failed.length > 3 ? ` (+${failed.length - 3} more)` : '';
            addNotification(`${opLabel} finished with errors: ${result.succeeded} ok, ${failed.length} failed — ${reasons}${more}. Use Retry on the task to retry the failed items.`, 'error');
        } else {
            addNotification(`${result.succeeded} item(s) pasted`, 'success');
        }
        fmLoad(destDir, root);  // Refresh to show new state
        _fmSyncActionButtons(root, state);
        return true;
    } catch(e) { addNotification(e.message, 'error'); return false; } finally { state._pasteBusy = false; }
}

// Undo the newest move/rename (#45). The backend keeps a small per-user stack
// (services/file_undo.py); an empty stack answers 404 and a stale one 409 —
// both are surfaced as-is. The current folder refreshes afterwards.
export async function fmUndoLastOp() {
    const root = _getActiveFmRoot(); if (!root) return;
    try {
        const resp = await apiFetch('/api/files/undo', { method: 'POST' });
        if (resp.ok) {
            const d = await resp.json().catch(() => ({}));
            addNotification(`Undid ${d.kind === 'rename' ? 'rename' : 'move'} of ${d.undone} item${d.undone === 1 ? '' : 's'}`, 'success');
            fmLoad(undefined, root);
        } else if (resp.status === 404) {
            addNotification('Nothing to undo', 'info');
        } else {
            addNotification(await readErrorDetail(resp), 'error');
        }
    } catch (e) { addNotification(e.message, 'error'); }
}

/**
 * Poll a background file op (copy/move/delete/trash/purge) until it finishes,
 * driving a row in the shared task center (core/progress.js) — the same panel
 * uploads and package jobs use.
 *
 * `deferMs` creates the row only when the operation is not instantly done, so a
 * single small file does not flash a progress row.
 */
const FM_OP_VERBS = {
    copy: { running: 'Copying', done: 'Copied' },
    move: { running: 'Moving', done: 'Moved' },
    hard_delete: { running: 'Deleting', done: 'Deleted' },
    trash: { running: 'Moving to Trash', done: 'Moved to Trash' },
    purge: { running: 'Deleting from Trash', done: 'Deleted from Trash' },
};

export async function _trackFileOp(opId, itemCount, action = 'copy', { deferMs = 0, retry = null } = {}) {
    const verbs = FM_OP_VERBS[action] || { running: 'Working', done: 'Done' };
    let task = null;
    const ensureTask = () => {
        if (!task) {
            task = startTask({
                appId: 'files',
                title: `${verbs.running} ${itemCount} item${itemCount === 1 ? '' : 's'}…`,
                total: itemCount,
                testIdPrefix: 'fm-op',
                // Cooperative cancel (#460): the backend stops after the current
                // batch item; the poll below picks up the 'cancelled' snapshot.
                onCancel: () => { apiFetch(`/api/files/ops/${opId}/cancel`, { method: 'POST' }).catch(() => {}); },
                // Retry failed items (#462): core/progress.js renders the Retry
                // button only while the row status is 'failed'.
                retry,
            });
        }
        return task;
    };
    let timer = deferMs > 0 ? setTimeout(ensureTask, deferMs) : null;
    if (deferMs <= 0) ensureTask();
    try {
        let delayMs = 400;
        for (;;) {
            await new Promise(r => setTimeout(r, delayMs));
            delayMs = 1000;
            const resp = await apiFetch(`/api/files/ops/${opId}`);
            if (!resp.ok) throw new Error(resp.status === 404 ? 'Operation no longer available (server restarted?)' : await readErrorDetail(resp));
            const snap = await resp.json();
            if (snap.status !== 'running') {
                if (timer) { clearTimeout(timer); timer = null; }
                const firstFailed = (snap.details || []).find(d => d.status !== 'ok');
                if (snap.status === 'cancelled') {
                    ensureTask().finish('cancelled', {
                        percent: 100,
                        detail: `Cancelled — ${snap.succeeded} done${snap.failed ? `, ${snap.failed} failed` : ''}`,
                    });
                } else {
                    ensureTask().finish(snap.failed > 0 ? 'failed' : 'done', {
                        percent: 100,
                        detail: snap.failed > 0
                            ? `${snap.failed} failed — ${_fmDeleteReason(firstFailed)}`
                            : `${verbs.done} ${snap.succeeded} item${snap.succeeded === 1 ? '' : 's'}`,
                    });
                }
                return snap;
            }
            if (task) {
                task.update({
                    percent: snap.percent,
                    index: snap.index,
                    total: snap.total,
                    detail: snap.current || verbs.running,
                    bytesDone: snap.bytes_done,
                    bytesTotal: snap.bytes_total,
                });
            }
        }
    } catch (e) {
        if (timer) { clearTimeout(timer); timer = null; }
        addNotification(e.message, 'error');
        ensureTask().finish('failed', { detail: e.message });
        return null;
    } finally {
        if (timer) clearTimeout(timer);
    }
}

/** Human-readable reason for one failed delete/trash entry. */
function _fmDeleteReason(detail) {
    if (detail && detail.reason) return detail.reason;
    const status = String((detail && detail.status) || '');
    if (status === 'permission_denied') return 'permission denied (the ethos-nas service user cannot access it)';
    if (status === 'not_found') return 'no longer exists';
    if (status.startsWith('error: ')) return status.slice(7);
    return status || 'failed';
}

/** One summary toast for a finished delete/trash/purge op, with reasons. */
export function _fmReportOpResult(result, title, doneVerb) {
    if (result.status === 'cancelled') {
        addNotification(`${title}: cancelled — ${result.succeeded} item${result.succeeded === 1 ? '' : 's'} done`, 'info');
        return;
    }
    const failed = (result.details || []).filter(d => d.status !== 'ok');
    if (!failed.length) {
        addNotification(`${result.succeeded} item${result.succeeded === 1 ? '' : 's'} ${doneVerb}`, 'success');
        return;
    }
    const reasons = failed.slice(0, 3).map(d => `${d.name}: ${_fmDeleteReason(d)}`).join('; ');
    const more = failed.length > 3 ? ` (+${failed.length - 3} more)` : '';
    addNotification(`${title}: ${result.succeeded} ok, ${failed.length} failed — ${reasons}${more}`, 'error');
}

// ── Inline Rename (F2 key) ────────────────────────────────────────────────────
export function fmRenameSelected() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state.selected.size !== 1) { addNotification('Select exactly one item to rename', 'info'); return; }
    const name = [...state.selected][0];
    // Find the file item element
    const item = root.querySelector(`.fm-file-item[data-name="${CSS.escape(name)}"], .fm-list-row[data-name="${CSS.escape(name)}"]`);
    if (!item) return;
    // Get the name display element
    const nameEl = item.querySelector('.fm-file-name, td:first-child span:last-child');
    if (!nameEl || item.classList.contains('fm-renaming')) return;
    item.classList.add('fm-renaming');
    const origText = nameEl.textContent;
    const input = document.createElement('input');
    input.type = 'text';
    input.value = origText;
    input.className = 'fm-inline-rename-input';
    input.style.cssText = 'background:var(--surface-1);border:1px solid var(--accent);border-radius:4px;color: var(--text-1);font-size:13px;padding:2px 6px;width:80%;outline:none;';
    // Replace name content with input
    nameEl.textContent = '';
    nameEl.appendChild(input);
    input.focus();
    input.select();
    // Preselect the base name only (keep the extension) — Nautilus / Finder behaviour.
    const _dot = origText.lastIndexOf('.');
    try { input.setSelectionRange(0, _dot > 0 ? _dot : origText.length); } catch { /* not focusable */ }

    let settled = false;
    const cleanup = () => { input.removeEventListener('keydown', onKey); input.removeEventListener('blur', onBlur); };
    const finishRename = async (save) => {
        // One-shot: Enter / Escape is often followed by a blur, and the old code
        // submitted a second rename request that failed with "Path not found".
        if (settled) return;
        settled = true;
        cleanup();
        item.classList.remove('fm-renaming');
        const newName = input.value.trim();
        if (!save || !newName || newName === origText) { nameEl.textContent = origText; return; }
        try {
            const path = item.getAttribute('data-path') || state.path + '/' + origText;
            const resp = await apiFetch('/api/files/rename', {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({path, new_name: newName})
            });
            if (resp.ok) {
                addNotification('Renamed to ' + newName, 'success');
                fmLoad(undefined, root);
            } else {
                addNotification(await readErrorDetail(resp), 'error');
                nameEl.textContent = origText;
            }
        } catch (e) {
            addNotification(e.message, 'error');
            nameEl.textContent = origText;
        }
    };
    const onKey = (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); finishRename(true); }
        else if (ev.key === 'Escape') { ev.preventDefault(); input.value = origText; finishRename(false); }
    };
    // Clicking elsewhere commits the rename (like a desktop file manager).
    const onBlur = () => setTimeout(() => finishRename(true), 150);
    input.addEventListener('keydown', onKey);
    input.addEventListener('blur', onBlur);
}

export async function _renameItem(name, path) {
    const root = _getActiveFmRoot();
    if (!root) return;
    const state = _getFmStateForRoot(root);
    if (!state) return;
    
    const newName = await showPrompt('Rename', 'New name:', name);
    if (newName && newName !== name) {
        try {
            const resp = await apiFetch('/api/files/rename', {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({path, new_name: newName})
            });
            if (resp.ok) {
                addNotification('Renamed successfully', 'success');
                fmLoad(undefined, root);   // refresh the window the rename started in
            } else {
                addNotification(await readErrorDetail(resp), 'error');
            }
        } catch (e) {
            addNotification(e.message, 'error');
        }
    }
}

export async function _downloadFile(path, token) {
    try {
        const url = `/api/files/download?path=${encodeURIComponent(path)}&token=${encodeURIComponent(token)}`;
        // Use a hidden anchor with direct URL — browser handles full response (Content-Disposition + size) natively
        const a = document.createElement('a');
        a.href = url;
        a.download = path.split('/').filter(Boolean).pop() || 'download';
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        setTimeout(() => { a.remove(); }, 2000);
    } catch (e) {
        addNotification(`Download failed: ${e.message}`, 'error');
    }
}

export async function _copyPathToClipboard(path) {
    try {
        await navigator.clipboard.writeText(path);
        addNotification('Path copied to clipboard', 'success');
    } catch {
        // Fallback for older browsers or non-HTTPS contexts
        const ta = document.createElement('textarea');
        ta.value = path;
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        document.body.appendChild(ta);
        ta.select();
        try {
            document.execCommand('copy');
            addNotification('Path copied to clipboard', 'success');
        } catch {
            addNotification('Failed to copy path', 'error');
        }
        ta.remove();
    }
}

