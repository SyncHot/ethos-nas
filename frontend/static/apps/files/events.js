// EthOS NAS — File Manager upload queueing + real-time file events (#246, slice 7 of #240).
// Extracted verbatim from apps/files.js: fmUploadFiles (the <input type=file>
// entry), the /ws/files/events socket (connectFileEventsWs), handleFileEvent
// (optimistic DOM updates + notifications for create/rename/delete/move/trash/
// restore/extract) and _silentRefetch (re-list without a loading skeleton).
// The module registers its own WS connect plus the ethos:uploads-settled /
// ethos:uploads-changed listeners as side effects; apps/files.js imports it.
//
// Cycle note: every binding from ../files.js and ./load.js is only read inside
// function bodies, so the cycles are safe (see the note in apps/files.js).
import { apiFetch } from '../../core/api.js';
import { connectWs } from '../../core/ws.js';
import { startUpload, getUploadStatus } from '../../core/upload-engine.js';
import { addNotification } from '../../core/notification-center.js';
import { fmRenderGridView, fmRenderListView } from './render.js';
import { _fmApplyCanWrite, _fmUpdateSelectionStatus, _fmRenderUploadChip } from './load.js';
import { _getActiveFmRoot, _getFmStateForRoot } from '../files.js';

// ── File Upload ─────────────────────────────────────────────────────────────
export async function fmUploadFiles(fileList) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (!fileList || fileList.length === 0) return;
    try {
        // Chunked upload engine: parallel transfers + progress panel. The directory
        // refreshes via the WS file-events "upload" broadcast when each file completes.
        await startUpload(Array.from(fileList), state.path);
    } catch(e) { addNotification(`Upload failed: ${e.message}`, 'error'); }
}

// ── Real-Time File Event Listener (Task 4 — Reactive Sync) ───────────────────

let _wsFileEvents = null;  // core/ws.js controller for /ws/files/events

/**
 * Connect to the file events WebSocket endpoint for real-time mutation notifications.
 * Auto-reconnects on disconnect after 5 seconds.
 */
function connectFileEventsWs() {
    if (_wsFileEvents && !_wsFileEvents.closed) return;

    // Not authenticated yet (login screen) — skip; the page reloads after a
    // successful login, which re-runs this module and connects with the JWT.
    if (!localStorage.getItem('token')) return;

    // core/ws.js builds the URL (token in the query string) and owns the
    // reconnect/backoff policy, so a dead NAS is not polled every 5 s (P3-08).
    _wsFileEvents = connectWs('/ws/files/events', handleFileEvent, {
        appId: 'files',
        name: 'file-events',
        heartbeatMs: 25_000,
        onError: () => console.warn('[EthOS] File events WS error — reconnecting'),
    });
}

/**
 * Handle a received file mutation event.
 * 
 * Performs two actions:
 * 1. Silent Cache Invalidation: If the mutation's target matches the currently viewed directory,
 *    trigger a silent background refetch (no layout flicker).
 * 2. Optimistic UI Updates: For delete events, immediately remove items from DOM before backend completes.
 */
function handleFileEvent(ev) {
    // Desktop Trash badge: needs the signal even when no Files window is
    // open (this function used to return early before doing anything).
    if (ev && (ev.action === 'delete_soft' || ev.action === 'restore')) {
        document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
    }

    const roots = document.querySelectorAll('.fm-container');
    if (!roots.length) return;

    const actionLabel = { copy: 'Copied', move: 'Moved', delete_soft: 'Deleted (to trash)', delete_hard: 'Permanently deleted', zip: 'Archived', extract: 'Extracted', upload: 'Uploaded', rename: 'Renamed', mkdir: 'Created folder', touch: 'Created file', restore: 'Restored' }[ev.action] || ev.action;
    const names = new Set((ev.items || []).map(i => i.name).filter(Boolean));
    const itemCount = ev.items?.length || 1;
    let notified = false;

    // Every open Files window is updated — previously only the focused
    // one was, so a second window kept showing a stale directory.
    roots.forEach(root => {
        const state = _getFmStateForRoot(root); if (!state) return;
        const currentPath = state.path || '/';
        if (!_isPathInDirectory(ev.path, currentPath) && !_isPathInDirectory(currentPath, ev.path)) return;

        // ── Silent cache invalidation (no spinner, no layout flicker) ────────
        _silentRefetch(root);
        // Actions that report their own summary (delete/restore/extract) must
        // not toast twice — the operation that started them already did.
        if (!notified && !['delete_soft', 'delete_hard', 'restore', 'extract'].includes(ev.action)) {
            // Single-item actions read better without a count ("Created folder in /x").
            const msg = ['mkdir', 'touch', 'rename'].includes(ev.action)
                ? `${actionLabel} in ${currentPath}`
                : `${actionLabel} ${itemCount} item${itemCount === 1 ? '' : 's'} in ${currentPath}`;
            addNotification(msg, 'success');
            notified = true;
        }

        // ── Optimistic UI updates ───────────────────────────────────────────
        // Deletions: drop the row immediately, before the refetch lands.
        const rows = root.querySelectorAll('.fm-file-item, .fm-list-row, .fm-search-result');
        let changed = false;
        if (['delete_soft', 'delete_hard'].includes(ev.action)) {
            rows.forEach(f => {
                if (names.has(f.dataset?.name || f.getAttribute('data-name'))) { f.remove(); changed = true; }
            });
        } else if (['copy', 'move'].includes(ev.action)) {
            // Items added by another client — refetch so they get full metadata.
            const present = new Set(Array.from(rows).map(f => f.dataset?.name || f.getAttribute('data-name')));
            if ((ev.items || []).some(i => i.status === 'ok' && i.name && !present.has(i.name))) _silentRefetch(root);
        }
        if (changed) names.forEach(n => state.selected.delete(n));
    });
}

/**
 * Silent background refetch of current directory contents.
 * No spinner shown, no layout flicker — just updates the grid data directly.
 */
export async function _silentRefetch(root) {
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state._searchTerm) return;  // don't clobber search results with a directory refetch
    if (state._inTrash) return;     // the trash view is not a directory listing
    const seq = state._loadSeq || 0;

    try {
        const resp = await apiFetch(`/api/files?path=${encodeURIComponent(state.path)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        // A navigation/search started while this request was in flight — drop it.
        if ((state._loadSeq || 0) !== seq || state._inTrash || state._searchTerm) return;

        // Same visibility rules as fmLoad(): honour the hidden-files toggle so a
        // background refresh cannot reveal dotfiles the user has hidden.
        let files = data.files || [];
        if (!state._showHidden) files = files.filter(f => !f.name.startsWith('.'));
        state._canWrite = data.can_write !== false;

        // Update grid without showing loading state (no spinner animation)
        const contentEl = root.querySelector('.fm-content');
        if (contentEl) {
            if (state.viewMode === 'list') fmRenderListView(contentEl, files, state.path, state);
            else fmRenderGridView(contentEl, files, state.path, state);
            _fmApplyCanWrite(root, state);
            
            // Update status bar with new item count and selection state
            const itemsEl = root.querySelector('[data-testid="fm-statusbar-items"]');
            if (itemsEl) {
                const dirs = files.filter(f => f.is_dir).length;
                const fc = files.length - dirs;
                let txt = `${files.length} item${files.length === 1 ? '' : 's'}`;
                if (dirs > 0 && fc > 0) txt += ` (${dirs} folders, ${fc} files)`;
                else if (files.length > 0 && dirs === 0) txt += ' — files only';
                itemsEl.textContent = txt;
            }
            _fmUpdateSelectionStatus(root, state);
        }
    } catch (e) {
        // Silent failure — don't show error to user for background refetch (avoids noise)
        console.debug('[EthOS] Silent refetch failed:', e.message);
    }
}

/**
 * Check if a target path is within (or equal to) the given directory.
 * Used by handleFileEvent() to determine which directories are affected by mutations.
 */
function _isPathInDirectory(targetPath, dirPath) {
    const absTarget = targetPath.startsWith('/') ? targetPath : '/' + targetPath;
    const absDir = dirPath === '/' ? '/' : dirPath.endsWith('/') ? dirPath : dirPath + '/';
    return absTarget === dirPath || absTarget.startsWith(absDir);
}

// ── Initialize WebSocket connection on app load (auto-connect) ───────────────
connectFileEventsWs();  // Auto-connect when this module loads — every File Manager window gets real-time sync

// The upload engine emits this once the last queued transfer settles. Refresh
// every window here as well, so the listing stays correct even when the
// file-events WebSocket is down.
window.addEventListener('ethos:uploads-settled', () => {
    document.querySelectorAll('.fm-container').forEach(r => _silentRefetch(r));
});

// Live upload summary for the status bar (the engine throttles the event).
window.addEventListener('ethos:uploads-changed', (e) => {
    const detail = e.detail || getUploadStatus();
    document.querySelectorAll('.fm-container').forEach(r => _fmRenderUploadChip(r, detail));
});
