// EthOS NAS — File Manager directory loader + status-bar chrome (#246, slice 7 of #240).
// Extracted verbatim from apps/files.js: fmLoad (listing fetch + render + the
// scope-retry / restored-path fallbacks), the can-write gate (_fmApplyCanWrite),
// selection-aware toolbar state (_fmSyncActionButtons), the status-bar
// selection indicator (_fmSelectionStats / _fmUpdateSelectionStatus), the
// upload chip (_fmRenderUploadChip) and the sidebar storage footer
// (_fmRenderStorageFooter / _fmSkeletonHtml).
//
// Cycle note: every binding from ../files.js and ./navigation.js is only read
// inside function bodies, so the cycles are safe (see the note in apps/files.js).
import { apiFetch } from '../../core/api.js';
import { escapeAttr, escapeHtml, formatBytes } from '../../core/utils.js';
import { uiIcon } from '../../core/icons.js';
import { getUploadStatus } from '../../core/upload-engine.js';
import { fmRenderGridView, fmRenderListView } from './render.js';
import { _fmIsFavorite, fmRenderSidebar } from './sidebar.js';
import { _fmClipboard } from './ops.js';
import { fmBuildBreadcrumb, _fmSyncNavButtons } from './navigation.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, _fmIsAdmin, _fmResolveHome,
    _fmNonAdminStart, _fmSavePref,
} from '../files.js';

// ── Load & render directory ──────────────────────────────────────────────────
export async function fmLoad(path, root) {
    const activeRoot = root || _getActiveFmRoot(); if (!activeRoot) return;
    const state = _getFmStateForRoot(activeRoot); if (path !== undefined) state.path = path;
    state._inTrash = false;  // loading a real directory always leaves trash view
    state._trashScope = 'mine';  // …and the admin all-users view is per-visit
    state._searchTerm = null;  // …and exits the search results view
    // Sequence token: a slower, older listing must never overwrite a newer one
    // (rapid A → B navigation used to render A last when A's response arrived late).
    const seq = (state._loadSeq = (state._loadSeq || 0) + 1);
    { const si = activeRoot.querySelector(`#fm-search-input-${activeRoot.dataset?.fmWin}`); if (si && si.value) si.value = ''; const sc = activeRoot.querySelector('.fm-search-clear'); if (sc) sc.style.display = 'none'; }
    const contentEl = activeRoot.querySelector('.fm-content'), breadcrumbEl = activeRoot.querySelector('.fm-breadcrumb');
    if (!contentEl) return;
    // Transient states (skeleton/error/empty) are not grid layouts — drop the grid class so they center full-width
    contentEl.classList.remove('fm-grid');
    contentEl.innerHTML = _fmSkeletonHtml();
    try {
        const resp = await apiFetch(`/api/files?path=${encodeURIComponent(state.path)}`);
        if (!resp.ok) {
            // Surface the server's explanation (permission, not a directory…) instead of "HTTP 404".
            let detail = `HTTP ${resp.status}`;
            try { detail = (await resp.json()).detail || detail; } catch { /* non-JSON error body */ }
            const err = new Error(detail);
            err.status = resp.status;  // the catch below scope-retries on 403 (#91)
            throw err;
        }
        const data = await resp.json();
        if (state._loadSeq !== seq) return;  // superseded by a newer navigation
        state._canWrite = data.can_write !== false;
        if (breadcrumbEl && state && !activeRoot.querySelector('.fm-pathbar.editing')) {
            breadcrumbEl.innerHTML = fmBuildBreadcrumb(state.path, activeRoot);
            // Only nudge the trail when it really overflows (CSS ellipsis covers the rest).
            requestAnimationFrame(() => { if (breadcrumbEl.scrollWidth > breadcrumbEl.clientWidth) breadcrumbEl.scrollLeft = breadcrumbEl.scrollWidth; });
        }
        if (data.error && (!data.files || !data.files.length)) { contentEl.innerHTML = `<div class="fm-empty-state" style="color:#ef4444;"><div class="fm-empty-ic">${uiIcon('alert', 44)}</div><p>${escapeHtml(data.error)}</p></div>`; return; }
        let files = data.files || []; const cp = data.path || state.path;
        // A different directory always starts with an empty selection. Keeping
        // names that happen to exist in both places meant Delete could hit a
        // file the user never touched (folder/backup.tar → parent/backup.tar).
        const sameDir = (state._loadedPath === cp);
        state._loadedPath = cp;
        if (!sameDir) {
            state.selected.clear();
            state._anchorName = null;
        } else if (state.selected.size > 0) {
            // Same-path refresh (F5 / after paste): only drop entries that vanished.
            const names = new Set(files.map(f => f.name));
            for (const n of [...state.selected]) if (!names.has(n)) state.selected.delete(n);
            if (state._anchorName && !names.has(state._anchorName)) state._anchorName = null;
        }
        // Filter hidden files (dotfiles) unless _showHidden is true
        if (!state._showHidden) files = files.filter(f => !f.name.startsWith('.'));
        if (state.viewMode === 'list') fmRenderListView(contentEl, files, cp, state); else fmRenderGridView(contentEl, files, cp, state);
        // Keep the toolbar star button in sync with bookmarks state
        const starBtn = activeRoot.querySelector('[data-testid="fm-star-btn"]');
        if (starBtn) { const fav = _fmIsFavorite(state.path); starBtn.classList.toggle('active', fav); }
        _fmApplyCanWrite(activeRoot, state);
        // Remember this folder for the next time the app is opened; it is a valid
        // path now that the listing arrived.
        _fmSavePref('ethos-fm-last-path', state.path);
        state._restoredPath = false;
        _fmSyncNavButtons(activeRoot, state);
        await fmRenderSidebar(activeRoot);
        // Update status bar with item count, selected count, and free space
        const itemsEl = activeRoot.querySelector('[data-testid="fm-statusbar-items"]');
        const freeEl = activeRoot.querySelector('[data-testid="fm-statusbar-free"]');
        if (itemsEl) {
            const dirs = files.filter(f => f.is_dir).length;
            const fcount = files.length - dirs;
            let txt = `${files.length} item${files.length === 1 ? '' : 's'}`;
            if (dirs > 0 && fcount > 0) txt += ` (${dirs} folders, ${fcount} files)`;
            else if (files.length > 0 && dirs === 0) txt += ' — files only';
            itemsEl.textContent = txt;
        }
        _fmUpdateSelectionStatus(activeRoot, state);
        // Fetch free disk space for the status bar + sidebar usage footer
        if (freeEl) {
            apiFetch('/api/system/status').then(r => r.ok ? r.json() : null).then(d => {
                if (d && d.disk && d.disk.free != null) {
                    freeEl.textContent = d.disk.total ? `${formatBytes(d.disk.free)} free of ${formatBytes(d.disk.total)}` : `free: ${formatBytes(d.disk.free)}`;
                    _fmRenderStorageFooter(activeRoot, d.disk);
                }
            }).catch(() => { freeEl.textContent = ''; });
        }
    } catch(e) {
        if (state._loadSeq !== seq) return;
        // A remembered folder can be gone (deleted, unmounted) — fall back to Home once
        // instead of dead-ending on an error screen. For non-admins "Home" is the
        // resolved home — '/home' itself is outside their scope (#91).
        if (state._restoredPath) {
            state._restoredPath = false;
            const home = _fmIsAdmin() ? '/home' : await _fmResolveHome();
            state.path = home; state.history = [home]; state.historyIndex = 0;
            fmLoad(home, activeRoot); return;
        }
        // #91: a non-admin landing outside their scope (stale remembered '/', a custom
        // home that is not /home/<name>, ".." from home → '/home') retries once against
        // the API-resolved home instead of showing the 403 wall.
        if (!_fmIsAdmin() && e.status === 403 && !state._scopeRetry) {
            state._scopeRetry = true;
            const home = await _fmResolveHome();
            if (home && home !== state.path) {
                state.path = home; state.history = [home]; state.historyIndex = 0;
                fmLoad(home, activeRoot); return;
            }
        }
        // "Go to Home" must never offer '/home' to a non-admin — it is out of scope (#91).
        const homeTarget = _fmIsAdmin() ? '/home' : _fmNonAdminStart();
        contentEl.innerHTML = `<div class="fm-empty-state" style="color:#ef4444;"><div class="fm-empty-ic">${uiIcon('error', 44)}</div><p>${escapeHtml(e.message)}</p>`
            + '<div style="display:flex;gap:8px;margin-top:8px;">'
            + `<button class="fm-act-btn" data-action="fm-refresh">${uiIcon('refresh', 13)} Retry</button>`
            + `<button class="fm-act-btn" data-action="fm-navigate" data-path="${escapeAttr(homeTarget)}">Go to Home</button>`
            + '</div></div>';
    }
}

/**
 * Reflect the directory's writability (`can_write` from GET /api/files) in the
 * toolbar: mutating actions are disabled and the status bar shows "read-only",
 * so the UI no longer offers operations that are guaranteed to fail with 403.
 */
export function _fmApplyCanWrite(root, state) {
    if (!root || !state) return;
    const ro = state._canWrite === false;
    const roEl = root.querySelector('[data-testid="fm-statusbar-ro"]');
    if (roEl) roEl.style.display = ro ? '' : 'none';
    root.querySelectorAll('.fm-empty-create').forEach(b => { b.style.display = ro ? 'none' : ''; });
    _fmSyncActionButtons(root, state);
}

/**
 * Selection-aware toolbar state. Copy / Cut / ZIP need a selection, Paste needs
 * a non-empty clipboard, every mutating action needs a writable folder. Without
 * this the buttons look clickable and only answer with a toast ("No items
 * selected") — a dead-end the UI can prevent.
 */
export function _fmSyncActionButtons(root, state) {
    if (!root || !state) return;
    const hasSel = state.selected.size > 0;
    const selCount = state.selected.size;
    const clipCount = _fmClipboard.paths.length;
    const hasClip = !!_fmClipboard.op && clipCount > 0;
    const ro = state._canWrite === false;
    const setBtn = (id, disabled, title) => {
        const b = root.querySelector(`[data-testid="${id}"]`);
        if (!b) return;
        b.disabled = !!disabled;
        if (title) b.title = title;
    };
    setBtn('fm-upload-btn', ro, ro ? 'Read-only folder — uploads are not allowed' : 'Upload files');
    setBtn('fm-new-folder-btn', ro, ro ? 'Read-only folder — cannot create folders' : 'New folder (Ctrl+Shift+N)');
    setBtn('fm-copy-btn', !hasSel, hasSel ? `Copy ${selCount} item${selCount === 1 ? '' : 's'} (Ctrl+C)` : 'Select items to copy');
    setBtn('fm-cut-btn', !hasSel, hasSel ? `Cut ${selCount} item${selCount === 1 ? '' : 's'} (Ctrl+X)` : 'Select items to cut');
    setBtn('fm-paste-btn', ro || !hasClip, hasClip ? `Paste ${clipCount} item${clipCount === 1 ? '' : 's'} (Ctrl+V)` : 'Clipboard is empty');
    setBtn('fm-zip-btn', !hasSel, hasSel ? `Download ${selCount} item${selCount === 1 ? '' : 's'} as ZIP` : 'Select items to download as ZIP');
}

function _fmSelectionStats(state) {
    let bytes = 0, files = 0, dirs = 0;
    const meta = state && state._fileMeta;
    if (meta) {
        for (const name of state.selected) {
            const f = meta.get(name);
            if (!f) continue;
            if (f.is_dir) dirs++;
            else { files++; bytes += f.size || 0; }
        }
    }
    return { bytes, files, dirs, count: state ? state.selected.size : 0 };
}

/** Status-bar "N selected · 12.4 MB" indicator. */
export function _fmUpdateSelectionStatus(root, state) {
    if (!root) return;
    const selectedCountEl = root.querySelector('[data-testid="fm-statusbar-selected"]');
    if (!selectedCountEl) return;
    if (!state || state.selected.size === 0) {
        selectedCountEl.textContent = '';
        selectedCountEl.style.display = 'none';
        return;
    }
    const { bytes, files, dirs } = _fmSelectionStats(state);
    const parts = [];
    if (files > 0) parts.push(formatBytes(bytes));
    if (dirs > 0) parts.push(`${dirs} folder${dirs === 1 ? '' : 's'}`);
    const detail = parts.length ? ` · ${parts.join(' · ')}` : '';
    selectedCountEl.textContent = `${state.selected.size} selected${detail} / `;
    selectedCountEl.style.display = '';
}

/**
 * Status-bar upload indicator: "Uploading 2 · 45%" / "1 upload failed" /
 * "3 uploaded", each prefixed with a core/icons.js glyph (arrowUp/alert/check
 * chrome, #233). Fed by the upload engine's ethos:uploads-changed event.
 * The percentage is rounded to 5% steps because the footer is a live region —
 * per-chunk updates would flood screen readers.
 */
export function _fmRenderUploadChip(root, detail) {
    if (!root) return;
    const chip = root.querySelector('[data-testid="fm-statusbar-upload"]');
    if (!chip) return;

    const d = detail || getUploadStatus();
    let text = '';
    let icon = '';
    let kind = '';
    if (d.active > 0) {
        const pct = Math.floor((d.percent || 0) / 5) * 5;
        icon = uiIcon('arrowUp', 12);
        text = `Uploading ${d.active} · ${pct}%`;
        kind = 'is-active';
    } else if (d.queued > 0) {
        icon = uiIcon('clock', 12);
        text = `${d.queued} waiting`;
        kind = 'is-active';
    } else if (d.failed > 0) {
        icon = uiIcon('alert', 12);
        text = `${d.failed} upload${d.failed === 1 ? '' : 's'} failed`;
        kind = 'is-failed';
    } else if (d.completed > 0) {
        icon = uiIcon('check', 12);
        text = `${d.completed} uploaded`;
        kind = 'is-done';
    }

    if (!text) {
        chip.textContent = '';
        chip.style.display = 'none';
        return;
    }
    const chipHtml = `${icon} ${text}`;
    if (chip.innerHTML !== chipHtml) chip.innerHTML = chipHtml;
    chip.className = `fm-status-upload ${kind}`.trim();
    chip.style.display = '';
    chip.title = (d.active > 0 || d.queued > 0)
        ? 'Upload in progress — click to open the upload panel'
        : (d.failed > 0 ? 'Upload failed — click for details' : 'Uploads finished — click to review');
}

/** Volume usage footer in the sidebar (reuses the status request). */
function _fmRenderStorageFooter(root, disk) {
    if (!root || !disk) return;
    const el = root.querySelector('[data-testid="fm-side-storage"]');
    if (!el) return;
    const total = Number(disk.total) || 0;
    const free = Number(disk.free) || 0;
    const used = Math.max(0, total - free);
    const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
    const fill = el.querySelector('.fm-side-storage-fill');
    const text = el.querySelector('.fm-side-storage-text');
    if (fill) {
        fill.style.width = `${pct.toFixed(1)}%`;
        fill.style.background = pct >= 90 ? '#e5484d' : (pct >= 75 ? '#f59e0b' : '');
    }
    if (text) text.textContent = total > 0
        ? `${formatBytes(used)} used of ${formatBytes(total)}`
        : `${formatBytes(free)} free`;
}

/** Shimmering placeholder tiles shown while a directory listing is loading. */
function _fmSkeletonHtml() {
    const tile = '<div class="fm-skeleton-tile"><div class="fm-skeleton-ic"></div><div class="fm-skeleton-line"></div></div>';
    return `<div class="fm-skeleton" aria-hidden="true">${tile.repeat(12)}</div>`;
}
