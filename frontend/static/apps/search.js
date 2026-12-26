// EthOS NAS — Universal Search (single-pane shell)
// Cross-volume file search: GET /api/files/universal-search, scopes from
// /api/files/search-roots.
import { escapeAttr, escapeHtml, formatBytes, getFileIcon } from '../core/utils.js';
import { apiRequest, getToken } from '../core/api.js';
import { errorState, wireStateActions } from '../core/states.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';
import { openPathInFiles } from '../core/app-links.js';
import { fmOpenInNewWindow } from './files.js';

const TYPE_CHIPS = [
    { id: 'all', label: 'All' },
    { id: 'images', label: 'Images' },
    { id: 'video', label: 'Video' },
    { id: 'audio', label: 'Audio' },
    { id: 'docs', label: 'Docs' },
    { id: 'archives', label: 'Archives' },
    { id: 'code', label: 'Code' },
];

const state = {
    roots: [],
    scope: 'auto',
    type: 'all',
    minSizeMb: 0,
    maxSizeMb: 0,
    dateFrom: '',
    dateTo: '',
    query: '',
    sort: 'date',
    results: null,
    items: [],
    offset: 0,
    elapsedMs: 0,
};

const PAGE_SIZE = 100;

const RECENT_KEY = 'ethos-us-recent';

function _readRecents() {
    try {
        const stored = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]');
        return Array.isArray(stored) ? stored.filter((item) => typeof item === 'string').slice(0, 8) : [];
    } catch { return []; }
}

function _remember(query) {
    const term = String(query || '').trim();
    if (!term) return;
    const next = [term, ..._readRecents().filter((item) => item !== term)].slice(0, 8);
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(next)); } catch { /* storage disabled */ }
}

let shell = null;
let searchTimer = null;
// Request sequencing (#282): every doSearch() bumps searchSeq and aborts the
// previous in-flight fetch, so a late response can never paint over a newer
// result (no more last-arrival-wins on scope/chip changes).
let searchSeq = 0;
let searchAbort = null;

export async function renderSearchPage(body) {
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'search',
        title: 'Universal Search',
        subtitle: 'Find files across every mounted volume.',
        icon: 'search',
        sections: [{ id: 'search', label: 'Search' }],
        rail: false,
        note: 'Search walks mounted roots in parallel and reports truncation.',
    });

    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <div class="ui-row" style="flex:1;">
                <input id="usQuery" class="ui-input" data-testid="us-query-input" type="search" autocomplete="off" spellcheck="false"
                       placeholder="Search files across all volumes…" aria-label="Search files" value="${escapeAttr(state.query)}">
                <button id="usGoBtn" class="ui-btn primary" data-testid="us-search-btn">${uiIcon('folder', ICON_SIZES.sm)} Search</button>
            </div>
        </div>
        <div class="ui-toolbar" id="usRecent" data-testid="us-recent"></div>
        <div class="ui-toolbar">
            <div class="ui-row">
                ${TYPE_CHIPS.map((chip) => `<button class="ui-btn small${state.type === chip.id ? ' primary' : ''}"
                    data-type="${chip.id}" data-testid="us-chip-${chip.id}" aria-pressed="${state.type === chip.id}">${chip.label}</button>`).join('')}
            </div>
            <div class="ui-row">
                <label class="ui-field" style="flex-direction:row;align-items:center;gap:6px;">
                    <span class="ui-label">Sort</span>
                    <select id="usSort" class="ui-select" data-testid="us-sort" aria-label="Sort results" style="width:auto;">
                        <option value="date"${state.sort === 'date' ? ' selected' : ''}>Newest first</option>
                        <option value="name"${state.sort === 'name' ? ' selected' : ''}>Name</option>
                        <option value="size"${state.sort === 'size' ? ' selected' : ''}>Largest first</option>
                    </select>
                </label>
                <label class="ui-field" style="flex-direction:row;align-items:center;gap:6px;">
                    <span class="ui-label">Min size (MB)</span>
                    <input id="usMinSize" class="ui-input" data-testid="us-minsize-input" type="number" min="0" step="1"
                           value="${state.minSizeMb}" style="width:80px;">
                </label>
                <label class="ui-field" style="flex-direction:row;align-items:center;gap:6px;">
                    <span class="ui-label">Max size (MB)</span>
                    <input id="usMaxSize" class="ui-input" data-testid="us-maxsize-input" type="number" min="0" step="1"
                           value="${state.maxSizeMb}" style="width:80px;">
                </label>
                <label class="ui-field" style="flex-direction:row;align-items:center;gap:6px;">
                    <span class="ui-label">Modified</span>
                    <input id="usDateFrom" class="ui-input" data-testid="us-date-from" type="date"
                           value="${escapeAttr(state.dateFrom)}" style="width:150px;" aria-label="Modified from date">
                    <span class="ui-muted">–</span>
                    <input id="usDateTo" class="ui-input" data-testid="us-date-to" type="date"
                           value="${escapeAttr(state.dateTo)}" style="width:150px;" aria-label="Modified to date">
                </label>
                <select aria-label="Search scope" id="usScope" class="ui-select" data-testid="us-scope-select" style="width:auto;">
                    <option value="auto"${state.scope === 'auto' ? ' selected' : ''}>All volumes</option>
                </select>
            </div>
        </div>
        <div id="usResults" data-testid="us-results">
            ${state.results ? renderResults() : '<div class="ui-empty">Type a name (or part of it) and press Enter.<br>Search runs across all mounted volumes in parallel.</div>'}
        </div>`;

    const input = shell.view.querySelector('#usQuery');
    input.focus();
    input.addEventListener('keydown', (event) => { if (event.key === 'Enter') doSearch(); });
    input.addEventListener('input', () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => { if ((input.value || '').trim().length >= 2) doSearch(); }, 500);
    });
    shell.view.querySelector('#usGoBtn')?.addEventListener('click', () => doSearch());

    const scopeSelect = shell.view.querySelector('#usScope');
    _appendRoots(scopeSelect);
    scopeSelect.addEventListener('change', () => {
        state.scope = scopeSelect.value;
        doSearch();
    });

    shell.view.querySelectorAll('[data-type]').forEach((chip) => {
        chip.addEventListener('click', () => {
            if (state.type === chip.dataset.type) return;
            state.type = chip.dataset.type;
            shell.view.querySelectorAll('[data-type]').forEach((other) => {
                const active = other.dataset.type === state.type;
                other.classList.toggle('primary', active);
                other.setAttribute('aria-pressed', String(active));
            });
            if (state.query.trim()) doSearch();
        });
    });

    shell.view.querySelector('#usSort')?.addEventListener('change', (event) => {
        state.sort = event.target.value || 'date';
        if (state.results) shell.view.querySelector('#usResults').innerHTML = renderResults();
    });
    // mtime range filter: changing either date re-runs the search (#507).
    const onDateChange = () => {
        state.dateFrom = shell.view.querySelector('#usDateFrom')?.value || '';
        state.dateTo = shell.view.querySelector('#usDateTo')?.value || '';
        if (state.query.trim()) doSearch();
    };
    shell.view.querySelector('#usDateFrom')?.addEventListener('change', onDateChange);
    shell.view.querySelector('#usDateTo')?.addEventListener('change', onDateChange);
    shell.view.querySelector('#usRecent')?.addEventListener('click', (event) => {
        const chip = event.target.closest('[data-recent]');
        if (!chip) return;
        input.value = chip.dataset.recent;
        doSearch();
    });
    _paintRecent();

    shell.view.querySelector('#usResults')?.addEventListener('click', (event) => {
        if (event.target.closest('[data-download]')) return;
        if (event.target.closest('[data-testid="us-load-more"]')) { loadMore(); return; }
        const filesBtn = event.target.closest('[data-open-files]');
        if (filesBtn) { openPathInFiles(filesBtn.dataset.openFiles); return; }
        const row = event.target.closest('.ui-result-row[data-open]');
        if (row) openAt(row.dataset.open);
    });

    await loadRoots(scopeSelect);
    shell.setStatus('Ready', 'ok');
}

function _appendRoots(select) {
    for (const root of state.roots) {
        if ([...select.options].some((option) => option.value === root.path)) continue;
        const option = document.createElement('option');
        option.value = root.path;
        option.textContent = root.label || root.path;
        if (state.scope === root.path) option.selected = true;
        select.appendChild(option);
    }
}

async function loadRoots(select) {
    try {
        const data = await apiRequest('/api/files/search-roots');
        if (!shell?.root.isConnected) return;
        state.roots = data.roots || [];
        _appendRoots(select);
    } catch (err) {
        // Non-fatal: automatic scopes still work server-side.
        logError('Search: search roots unavailable', err?.detail || err?.message);
    }
}

async function doSearch() {
    if (!shell) return;
    // An explicit submit supersedes any pending debounce tick, so Enter/click
    // never double-fires the same query (#282).
    clearTimeout(searchTimer);
    searchTimer = null;
    const input = shell.view.querySelector('#usQuery');
    const query = (input?.value || '').trim();
    if (!query) return;
    state.query = query;
    state.minSizeMb = Math.max(0, parseFloat(shell.view.querySelector('#usMinSize')?.value || '0') || 0);
    state.maxSizeMb = Math.max(0, parseFloat(shell.view.querySelector('#usMaxSize')?.value || '0') || 0);
    // A new query always restarts pagination (#507).
    state.offset = 0;

    const resultsEl = shell.view.querySelector('#usResults');
    if (resultsEl) resultsEl.innerHTML = '<div class="ui-empty">Searching all volumes…</div>';
    shell.setStatus('Searching…');

    // Sequence this request (#282): abort any in-flight search and tag this
    // one, so only the newest request may render results or touch the button.
    searchAbort?.abort();
    const controller = new AbortController();
    searchAbort = controller;
    const seq = ++searchSeq;
    const isCurrent = () => seq === searchSeq && shell?.root.isConnected;

    const goBtn = shell.view.querySelector('#usGoBtn');
    if (goBtn) goBtn.disabled = true; // no double-submit while a search runs

    const started = performance.now();
    try {
        const result = await apiRequest(`/api/files/universal-search?${_buildParams(0).toString()}`, { signal: controller.signal });
        if (!isCurrent()) return;
        state.results = result;
        state.items = result?.results || [];
        state.elapsedMs = Math.round(performance.now() - started);
        _remember(query);
        _paintRecent();
        shell.view.querySelector('#usResults').innerHTML = renderResults();
        shell.setStatus(`${state.results?.total ?? 0} result(s) in ${(state.elapsedMs / 1000).toFixed(1)}s`, 'ok');
    } catch (err) {
        if (!isCurrent()) return; // superseded or aborted — a newer request owns the UI
        state.results = null;
        resultsEl.innerHTML = errorState({ detail: err?.detail || err?.message || 'Search failed' });
        // Issue 281: bind the error card's Retry button so it re-runs the search.
        wireStateActions(resultsEl, { retry: () => doSearch() });
        shell.setStatus('Search failed', 'error');
        logError('Search: request failed', err?.detail || err?.message);
    } finally {
        if (seq === searchSeq) {
            const btn = shell?.view.querySelector('#usGoBtn');
            if (btn) btn.disabled = false;
        }
    }
}

function _buildParams(offset) {
    const params = new URLSearchParams({ q: state.query, type: state.type, limit: String(PAGE_SIZE) });
    if (state.scope !== 'auto') params.set('roots', state.scope);
    if (state.minSizeMb > 0) params.set('min_size_mb', String(state.minSizeMb));
    if (state.maxSizeMb > 0) params.set('max_size_mb', String(state.maxSizeMb));
    if (state.dateFrom) params.set('date_from', state.dateFrom);
    if (state.dateTo) params.set('date_to', state.dateTo);
    if (offset > 0) params.set('offset', String(offset));
    return params;
}

// Fetch the next page and append it to the accumulated results (#507). The
// server stops each root's walk early, so paging never re-walks the tree.
async function loadMore() {
    if (!shell || !state.results?.truncated_any) return;
    const btn = shell.view.querySelector('[data-testid="us-load-more"]');
    if (btn) btn.disabled = true;
    state.offset += PAGE_SIZE;
    try {
        const result = await apiRequest(`/api/files/universal-search?${_buildParams(state.offset).toString()}`);
        const seen = new Set((state.items || []).map((item) => item.path));
        for (const item of result?.results || []) {
            if (!seen.has(item.path)) state.items.push(item);
        }
        state.results = { ...result, total: state.items.length };
        shell.view.querySelector('#usResults').innerHTML = renderResults();
        shell.setStatus(`${state.items.length} result(s) loaded`, 'ok');
    } catch (err) {
        state.offset -= PAGE_SIZE; // roll back so a retry asks for the same page
        if (btn) btn.disabled = false;
        logError('Search: load-more failed', err?.detail || err?.message);
    }
}

function _paintRecent() {
    const host = shell?.view.querySelector('#usRecent');
    if (!host) return;
    const recents = _readRecents();
    host.style.display = recents.length ? '' : 'none';
    host.innerHTML = recents.length
        ? `<span class="ui-muted">Recent:</span>${recents.map((term) =>
            `<button class="ui-btn small" data-recent="${escapeAttr(term)}" data-testid="us-recent-item">${escapeHtml(term)}</button>`).join('')}`
        : '';
}

function _sortedResults(items) {
    const sorted = [...items];
    if (state.sort === 'name') sorted.sort((a, b) => String(a.name).localeCompare(String(b.name)));
    else if (state.sort === 'size') sorted.sort((a, b) => (Number(b.size) || 0) - (Number(a.size) || 0));
    else sorted.sort((a, b) => (Number(b.modified) || 0) - (Number(a.modified) || 0));
    return sorted;
}

function renderResults() {
    const result = state.results;
    const items = state.items || [];
    if (!result) return '<div class="ui-empty">No results yet.</div>';
    if (items.length === 0) {
        return `<div class="ui-empty">No files matching “${escapeHtml(result.query)}” in the selected scope.</div>`;
    }

    const skipped = (result.skipped_roots || []).map((entry) => escapeHtml(entry.root)).join(', ');
    let html = `<div class="ui-toolbar">
        <p class="ui-muted">${items.length} result${items.length === 1 ? '' : 's'} for “${escapeHtml(result.query)}”
            in ${(state.elapsedMs / 1000).toFixed(1)}s across ${(result.roots || []).length} scope${(result.roots || []).length === 1 ? '' : 's'}
            ${result.truncated_any ? ' · more results available' : ''}</p>
    </div>`;
    if (skipped) html += `<div class="ui-callout">Skipped unavailable scope(s): ${skipped}</div>`;

    const groups = new Map();
    for (const stat of result.roots || []) {
        if (stat.count > 0) groups.set(stat.root, { stat, items: [] });
    }
    for (const item of _sortedResults(items)) {
        let group = groups.get(item.root);
        if (!group) { group = { stat: { root: item.root, count: 0, truncated: false }, items: [] }; groups.set(item.root, group); }
        group.items.push(item);
    }

    for (const [root, group] of groups) {
        html += `<section class="ui-panel">
            <div class="ui-toolbar">
                <h2 class="path">${escapeHtml(root)}</h2>
                <span class="ui-tag">${group.items.length} result${group.items.length === 1 ? '' : 's'}${group.stat.truncated ? ' · truncated' : ''}</span>
            </div>
            <div class="ui-panel-body ui-list">${group.items.map(renderRow).join('')}</div>
        </section>`;
    }
    if (result.truncated_any) {
        html += `<div class="ui-toolbar"><button id="usLoadMore" class="ui-btn" data-testid="us-load-more">Load more results</button></div>`;
    }
    return html;
}

function renderRow(item) {
    const isDir = Boolean(item.is_dir);
    const icon = getFileIcon(item.name, isDir ? 'dir' : 'file');
    const parent = item.path.includes('/') ? item.path.substring(0, item.path.lastIndexOf('/')) || '/' : '/';
    const openPath = isDir ? item.path : parent;
    const downloadUrl = isDir ? '' : `/api/files/download?path=${encodeURIComponent(item.path)}&token=${encodeURIComponent(getToken() || '')}`;
    return `<div class="ui-result-row" data-open="${escapeAttr(openPath)}" data-testid="us-result-row">
        <span class="ui-result-icon">${icon}</span>
        <div style="flex:1;min-width:0;">
            <div style="font-weight:500;">${escapeHtml(item.name)}</div>
            <p class="ui-muted path">${escapeHtml(isDir ? item.path : parent)}</p>
        </div>
        ${isDir ? '' : `<span class="ui-tag">${escapeHtml(formatBytes(item.size || 0))}</span>`}
        <span class="ui-muted">${escapeHtml(shortDate(item.modified))}</span>
        <button class="ui-btn small" data-open-files="${escapeAttr(isDir ? item.path : parent)}"
                data-testid="us-open-files" title="Open in Files">Open folder</button>
        ${isDir ? '' : `<a href="${escapeAttr(downloadUrl)}" download data-download class="ui-btn small" title="Download">${uiIcon('download', ICON_SIZES.md)}</a>`}
    </div>`;
}

function shortDate(ts) {
    if (!ts) return '';
    try {
        return new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
    } catch (err) {
        logError('Search: could not format a date', err?.message || String(err));
        return '';
    }
}

function openAt(path) {
    if (!path) return;
    if (typeof fmOpenInNewWindow === 'function') { fmOpenInNewWindow(path); return; }
    openPathInFiles(path);
}
