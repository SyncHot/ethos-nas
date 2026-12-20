// EthOS NAS — File Manager in-window search (extracted from apps/files.js, #237).
// Server-side recursive search from the current directory (backend
// /api/files/search). This is distinct from the desktop Search app in
// apps/search.js — do not merge the two. The FM helpers below are imported
// from files.js; the import cycle is safe because they are only read inside
// function bodies, never at module-evaluation time (same pattern as
// files/trash.js and fm-controls.js).
import { escapeAttr, escapeHtml, formatBytes, getFileIcon } from '../../core/utils.js';
import { apiFetch } from '../../core/api.js';
import { uiIcon } from '../../core/icons.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, fmLoad, fmNavigateTo,
    fmShowPreview, _fmIsTextFile, _IMAGE_EXTS, _AUDIO_EXTS,
} from '../files.js';

// Debounce handle for the search input — module-scoped (#215): no caller
// outside this module ever read it, so it never needed to live on window.
let _fmSearchTimer = null;
// `el` (the input element) is intentionally unused: the debounce only needs
// the timer; fmSearch() re-reads the input from the DOM. Prefixed to satisfy
// no-unused-vars while keeping the call-site signature stable.
export function fmSearchInput(_el) {
    clearTimeout(_fmSearchTimer);
    _fmSearchTimer = setTimeout(() => fmSearch(), 250);
}

/**
 * Recursive search from the current directory (backend /api/files/search).
 * Renders a results view; an empty term restores the normal directory listing.
 */
export async function fmSearch() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const searchInputId = `fm-search-input-${root.dataset.fmWin}`;
    const inputEl = document.getElementById(searchInputId);
    const searchTerm = (inputEl?.value || '').trim();
    const clearBtn = root.querySelector('.fm-search-clear');
    if (clearBtn) clearBtn.style.display = searchTerm ? '' : 'none';

    if (!searchTerm) {
        state._searchTerm = null;
        fmLoad(state.path, root);  // restore directory view
        return;
    }

    const contentEl = root.querySelector('.fm-content');
    const breadcrumbEl = root.querySelector('.fm-breadcrumb');
    if (!contentEl) return;
    state._searchTerm = searchTerm;
    state.selected.clear();
    state._anchorName = null;
    contentEl.classList.remove('fm-grid');
    if (breadcrumbEl) breadcrumbEl.innerHTML = `<span class="fm-crumb current" style="color:var(--fm-accent);">${uiIcon('search', 13)} "${escapeHtml(searchTerm)}" in ${escapeHtml(state.path)}</span>`;
    contentEl.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;"><div class="spinner"></div></div>';

    try {
        const resp = await apiFetch(`/api/files/search?q=${encodeURIComponent(searchTerm)}&path=${encodeURIComponent(state.path)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        // Stale-response guard: user may have cleared or navigated while waiting
        if (state._searchTerm !== searchTerm) return;
        const results = data.results || [];

        const itemsEl = root.querySelector('[data-testid="fm-statusbar-items"]');
        if (itemsEl) itemsEl.textContent = `${results.length} match${results.length === 1 ? '' : 'es'}${data.truncated ? ' (showing first 500)' : ''}`;

        if (results.length === 0) {
            contentEl.innerHTML = `<div class="fm-empty-state"><div class="fm-empty-ic">${uiIcon('search', 44)}</div><div class="fm-empty-title">No matches for "${escapeHtml(searchTerm)}"</div></div>`;
            return;
        }

        let html = '<table class="fm-list-table"><thead><tr>' +
            `<th style="cursor:default;">Name</th><th style="cursor:default;width:auto;">Location</th><th style="cursor:default;text-align:right !important;">Size</th>` +
            '</tr></thead><tbody>';
        for (const r of results) {
            const parent = r.path.substring(0, Math.max(r.path.lastIndexOf('/'), 1)) || '/';
            html += `<tr class="fm-search-result" data-name="${escapeAttr(r.name)}" data-isdir="${r.is_dir}" data-path="${escapeAttr(r.path)}" data-parent="${escapeAttr(parent)}" data-action="fm-search-open-result" data-dblclick-action="fm-search-open-file" data-contextmenu-action="fm-item-context" title="Open containing folder">` +
                `<td><span>${r.is_dir ? getFileIcon(r.name, 'dir') : getFileIcon(r.name, 'file')}<span class="fm-file-name-inline">${escapeHtml(r.name)}</span></span></td>` +
                `<td style="color:var(--fm-secondary);font-size:12px;">${escapeHtml(parent)}</td>` +
                `<td style="text-align:right;font-family:monospace;color: var(--text-2);">${r.is_dir ? '—' : formatBytes(r.size || 0)}</td></tr>`;
        }
        html += '</tbody></table>';
        contentEl.innerHTML = html;
    } catch (e) {
        if (state._searchTerm !== searchTerm) return;
        contentEl.innerHTML = `<div class="fm-empty-state"><div class="fm-empty-ic">${uiIcon('error', 44)}</div><p>${escapeHtml(e.message)}</p></div>`;
    }
}

export function fmSearchOpenResult(parentPath) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const inputEl = document.getElementById(`fm-search-input-${root.dataset.fmWin}`);
    if (inputEl) inputEl.value = '';
    state._searchTerm = null;
    fmNavigateTo(parentPath);  // fmLoad exits search view and loads the folder
}

// Double-click on a search result: open the item itself (dir → enter, image → gallery,
// text/code → preview panel). Other types go to the containing folder where full actions exist.
export function fmSearchOpenFile(path, isDir) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const inputEl = document.getElementById(`fm-search-input-${root.dataset.fmWin}`);
    if (inputEl) inputEl.value = '';
    state._searchTerm = null;

    if (isDir) { fmNavigateTo(path); return; }
    const name = path.split('/').filter(Boolean).pop() || '';
    const parent = path.substring(0, Math.max(path.lastIndexOf('/'), 1)) || '/';
    const ext = '.' + (name.toLowerCase().split('.').pop() || '');
    if (_IMAGE_EXTS.has(ext)) {
        window.__fmGalleryCtx = { dir: parent, files: [{ name, path, is_dir: false }], index: 0 };
        openApp('gallery');
    } else if (_AUDIO_EXTS.has(ext) || ext === '.pdf') {
        fmShowPreview(path, false);
    } else if (_fmIsTextFile(name)) {
        fmShowPreview(path, false);
    } else {
        fmNavigateTo(parent);
    }
}
