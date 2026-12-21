// EthOS NAS — File Manager breadcrumb/pathbar + history navigation (#246, slice 7 of #240).
// Extracted verbatim from apps/files.js: the collapsible breadcrumb trail
// (fmBuildBreadcrumb), its "…" overflow menu, Explorer-style path editing
// (fmStartPathEdit / fmPathInputKey / fmPathInputBlur / fmPathbarClick), the
// Back/Forward button state (_fmSyncNavButtons) and the history helpers
// (fmNavigateTo / fmNavigateBack / fmNavigateForward / fmRefresh).
//
// Cycle note: fmLoad lives in ./load.js and reads fmBuildBreadcrumb /
// _fmSyncNavButtons back from here; every cross-module call happens inside
// function bodies, so the files.js ↔ navigation.js ↔ load.js cycle is safe.
import { escapeAttr, escapeHtml } from '../../core/utils.js';
import { addNotification } from '../../core/notification-center.js';
import { _fmBuildContextMenu } from './contextmenu.js';
import { fmOpenTrash } from './trash.js';
import { fmSearch } from './search.js';
import { fmLoad } from './load.js';
import { _getActiveFmRoot, _getFmStateForRoot } from '../files.js';

/** Enable/disable Back / Forward to match this window's history. */
export function _fmSyncNavButtons(root, state) {
    if (!root || !state) return;
    const back = root.querySelector('[data-testid="fm-nav-back"]');
    const fwd = root.querySelector('[data-testid="fm-nav-forward"]');
    if (back) back.disabled = !(state.historyIndex > 0);
    if (fwd) fwd.disabled = !(state.historyIndex < (state.history?.length || 1) - 1);
}

//: Above this many segments the middle of the trail collapses into "…".
const FM_CRUMB_MAX = 4;
const FM_CRUMB_SEP = '<span class="fm-crumb-sep" aria-hidden="true">›</span>';

function _fmCrumb(name, path, cls = '') {
    return `<span class="fm-crumb ${cls}" data-path="${escapeAttr(path)}" title="${escapeAttr(path)}" data-action="fm-navigate">${escapeHtml(name)}</span>`;
}

export function fmBuildBreadcrumb(path, root) {
    if (!path || path === '/') return '<span class="fm-crumb current" data-path="/" title="/">/</span>';
    const crumbs = []; let acc = '';
    path.split('/').filter(Boolean).forEach((part, idx, arr) => {
        acc += '/' + part;
        crumbs.push({ name: part, path: acc, last: idx === arr.length - 1 });
    });
    let html = _fmCrumb('/', '/');
    if (crumbs.length > FM_CRUMB_MAX) {
        // Collapse the middle: long paths used to be clipped mid-word by the
        // path bar (the trail just scrolled sideways).
        const hidden = crumbs.slice(0, crumbs.length - 2);
        const head = crumbs[crumbs.length - 2], tail = crumbs[crumbs.length - 1];
        html += FM_CRUMB_SEP
            + `<span class="fm-crumb fm-crumb-more" data-crumbs="${escapeAttr(JSON.stringify(hidden))}" title="${hidden.length} more folder${hidden.length === 1 ? '' : 's'} — click to jump" aria-label="${hidden.length} more folders" data-action="fm-crumb-more">…</span>`
            + FM_CRUMB_SEP + _fmCrumb(head.name, head.path)
            + FM_CRUMB_SEP + _fmCrumb(tail.name, tail.path, 'current');
        return html;
    }
    html += crumbs.map(c => FM_CRUMB_SEP + _fmCrumb(c.name, c.path, c.last ? 'current' : '')).join('');
    return html;
}

/** "…" in the breadcrumb expands the collapsed middle segments. */
export function fmShowCrumbMenu(e, actionEl) {
    const el = actionEl || e.target;
    let hidden = [];
    try { hidden = JSON.parse(el.getAttribute('data-crumbs') || '[]'); } catch { /* corrupt payload — ignore */ }
    if (!hidden.length) return;
    const icon = '<path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>';
    _fmBuildContextMenu(e.clientX, e.clientY, hidden.map(c => ({
        testid: 'fm-crumb-' + c.name, label: c.name, icon,
        action: () => fmNavigateTo(c.path),
    })));
}

/** Clicking the empty part of the path bar starts editing (Explorer-style). */
export function fmPathbarClick(e) {
    if (e.target.closest && e.target.closest('.fm-crumb, .fm-path-edit, .fm-path-input')) return;
    fmStartPathEdit();
}

export function fmStartPathEdit(winId) {
    const root = winId ? document.querySelector(`.fm-container[data-fm-win="${CSS.escape(winId)}"]`) : _getActiveFmRoot();
    if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const bar = root.querySelector('.fm-pathbar');
    const input = bar && bar.querySelector('.fm-path-input');
    if (!bar || !input) return;
    bar.classList.add('editing');
    input.value = state.path;
    input.focus();
    input.select();
}

/** Enter = navigate, Esc / click-away = cancel. */
export function fmPathInputKey(e) {
    e.stopPropagation();  // never let the global file-manager shortcuts see this
    const input = e.target;
    const bar = input.closest('.fm-pathbar');
    if (!bar) return;
    if (e.key === 'Enter') {
        e.preventDefault();
        const root = bar.closest('.fm-container');
        const st = _getFmStateForRoot(root);
        let target = (input.value || '').trim();
        if (!target) { bar.classList.remove('editing'); return; }
        // Accept "home/marcin", "~/docs" and absolute paths alike.
        if (!target.startsWith('/') && !target.startsWith('~')) target = '/' + target;
        bar.classList.remove('editing');
        if (st && target === st.path) return;
        fmNavigateTo(target);
    } else if (e.key === 'Escape') {
        e.preventDefault();
        bar.classList.remove('editing');
        const root = bar.closest('.fm-container');
        const st = _getFmStateForRoot(root);
        const crumbs = bar.querySelector('.fm-breadcrumb');
        if (crumbs && st) crumbs.innerHTML = fmBuildBreadcrumb(st.path, root);
    }
}

export function fmPathInputBlur(e) {
    const bar = e && e.target ? e.target.closest('.fm-pathbar') : null;
    if (!bar) return;
    // Defer: a click on a crumb or the Enter handler must win over the blur.
    setTimeout(() => { if (!bar.contains(document.activeElement)) bar.classList.remove('editing'); }, 120);
}

// ── Navigation helpers ──
export function fmNavigateTo(path) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    // From trash/search views, re-navigating to the current path must reload the directory (not no-op)
    if (path === state.path && !state._inTrash && !state._searchTerm) return;
    // Push onto per-window history (truncate forward branch)
    state.history = state.history.slice(0, state.historyIndex + 1);
    state.history.push(path);
    state.historyIndex = state.history.length - 1;
    (async () => { try { await fmLoad(path, root); } catch(e) { addNotification(`Cannot open ${path}: ${e.message}`, 'error'); } })();
}
export function fmNavigateBack() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state.historyIndex > 0) {
        state.historyIndex--;
        fmLoad(state.history[state.historyIndex], root);
    }
}
export function fmNavigateForward() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state.historyIndex < state.history.length - 1) {
        state.historyIndex++;
        fmLoad(state.history[state.historyIndex], root);
    }
}
export function fmRefresh() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state._inTrash) { fmOpenTrash(); return; }   // re-fetch trash listing
    if (state._searchTerm) { fmSearch(); return; }   // re-run the active search
    fmLoad(state.path, root);                        // reload current directory
}
