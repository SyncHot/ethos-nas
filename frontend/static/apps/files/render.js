// EthOS NAS — File Manager grid/list rendering, thumbnail queue and sort menu
// (extracted from apps/files.js, #244). Owns fmRenderGridView / fmRenderListView,
// the lazy capped thumbnail queue (_fmPumpThumbs / _fmObserveThumbs incl. the
// video-thumb blob cache), _getFileKind and the Finder-style sort menu
// (fmSortBy / fmToggleSortMenu / _fmCloseSortMenu / _fmSortFiles). files.js
// re-exports the names other modules reach through it (files/video.js,
// files/contextmenu.js). The import cycle with ../files.js is safe: every
// binding imported from files.js is only read inside function bodies, never at
// module-evaluation time (same pattern as files/ops.js and files/dnd.js).
import { escapeAttr, escapeHtml, formatBytes, getFileIcon } from '../../core/utils.js';
import { uiIcon, ICON_SIZES } from '../../core/icons.js';
import { apiFetch } from '../../core/api.js';
import { _videoPlayer } from './video.js';
import { _closeContextMenu } from './contextmenu.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, _fmSaveSortPref, fmLoad,
    _fmIsFavorite, _FM_EMPTY_STATE_HTML, _fmDensity, _fmShortDate, _fmFullDate,
    svgIcon,
} from '../files.js';

export function fmRenderGridView(container, files, path, state) {
    // An empty folder is a dead end — show the call to action instead of a lone
    // ".." tile (the breadcrumb / Backspace still navigate up).
    if (files.length === 0) {
        container.classList.remove('fm-grid');
        container.removeAttribute('role');
        container.removeAttribute('aria-multiselectable');
        if (state) state._imagePaths = [];
        container.innerHTML = _FM_EMPTY_STATE_HTML;
        _fmSyncSortUI(container.closest('.fm-container'));
        return;
    }
    // Grid layout only when actually rendering tiles; transient states are centered full-width
    container.classList.add('fm-grid');
    container.setAttribute('role', 'listbox');
    container.setAttribute('aria-multiselectable', 'true');
    if (state) state._fileMeta = new Map(files.map(f => [f.name, f]));
    if (state) files = _fmSortFiles(files, state);
    _fmSyncSortUI(container.closest('.fm-container'));
    const _imgExts = ['.png','.jpg','.jpeg','.gif','.webp','.bmp','.svg'];
    const _videoExts = ['.mp4','.mkv','.mov','.avi','.webm','.flv','.m4v','.wmv','.ts','.mts'];
    // Request thumbnails at ~2x the rendered icon size for the active density.
    const thumbSize = ({ small: 96, medium: 128, large: 192 })[_fmDensity()] || 96;
    if (state) {
        state._imagePaths = [];
        files.forEach(f => {
            if (!f.is_dir && f.path) {
                const ext = '.' + f.path.split('/').filter(Boolean).pop().toLowerCase().split('.').pop();
                if (_imgExts.includes(ext)) state._imagePaths.push(f.path);
            }
        });
    }
    function _getExt(p) {
        const parts = p.split('/').filter(Boolean);
        const name = parts.pop() || '';
        const dot = name.lastIndexOf('.');
        return dot > 0 ? name.slice(dot).toLowerCase() : '';
    }
    let html = ''; if (path !== '/' && path !== '') { const pp = path.substring(0, path.lastIndexOf('/')) || '/'; html += `<div class="fm-file-item fm-parent-item" data-name=".." data-path="${escapeAttr(pp)}" data-action="fm-navigate">${getFileIcon('..', 'dir')}<div class="fm-file-name">..</div><div class="fm-file-meta">Parent folder</div></div>`; }
    files.forEach(f => {
        const sel = state.selected.has(f.name);
        const ext = _getExt(f.path || f.name);
        const isImg = !f.is_dir && _imgExts.includes(ext);
        const isVid = !f.is_dir && _videoExts.includes(ext);
        const tk = encodeURIComponent(localStorage.getItem('token') || '');
        // File Manager always uses the plain 320 px frame: no cinematic size,
        // no face-detection crop (face=0 uses its own cache slot server-side).
        const vidSize = 320;
        const star = _fmIsFavorite(f.path) ? `<span class="fm-item-star" title="Favorite">${uiIcon('star', ICON_SIZES.md)}</span>` : '';
        let iconHtml = '';
        if (isImg) {
            iconHtml = `<div class="fm-file-thumb-wrap"><img class="fm-grid-thumb" draggable="false" data-src="/api/files/thumbnail?path=${encodeURIComponent(f.path||'')}&size=${thumbSize}&token=${tk}" alt=""></div>`;
        } else if (isVid) {
            iconHtml = `<div class="fm-file-thumb-wrap fm-video-thumb"><img class="fm-grid-thumb" draggable="false" data-vid-src="/api/files/video-thumbnail?path=${encodeURIComponent(f.path||'')}&size=${vidSize}&face=0&token=${tk}" alt=""><div class="fm-video-play-badge">${uiIcon('play', ICON_SIZES.xl)}</div></div>`;
        } else {
            iconHtml = `<div class="fm-file-icon">${getFileIcon(f.name, f.is_dir ? 'dir' : 'file')}</div>`;
        }
        const meta = f.is_dir ? 'Folder' : `${formatBytes(f.size || 0)} · ${_fmShortDate(f.modified)}`;
        const tip = f.is_dir ? `${f.name} — Folder` : `${f.name} — ${formatBytes(f.size || 0)}${f.modified ? ' · ' + _fmFullDate(f.modified) : ''}`;
        html += `<div class="fm-file-item ${isVid ? 'fm-video-item ' : ''}${sel ? 'selected' : ''}" draggable="true" role="option" aria-selected="${sel}" title="${escapeAttr(tip)}" data-name="${escapeAttr(f.name)}" data-isdir="${f.is_dir}" data-path="${escapeAttr(f.path||'')}" data-action="fm-select" data-dblclick-action="fm-open" data-contextmenu-action="fm-item-context">${iconHtml}${star}<div class="fm-file-name">${escapeHtml(f.name)}</div><div class="fm-file-meta">${meta}</div></div>`;
    });
    container.innerHTML = html || _FM_EMPTY_STATE_HTML;
    _fmObserveThumbs(container);
}

// ── Thumbnail loading: lazy + capped concurrency ──────────────────
// A folder with thousands of images used to fire one thumbnail request per tile,
// saturating the browser's 6-connections-per-host pool so ordinary API calls
// (save, rename, this very listing) queued behind them and the UI froze. Tiles
// now carry `data-src` / `data-vid-src`; an IntersectionObserver enqueues only
// what is near the viewport and at most _FM_THUMB_MAX requests are in flight.
//
// Images load straight into <img>. Video frames are produced by a bounded
// background worker that answers 202 + Retry-After until the frame is ready —
// an <img> tag cannot see that status (it only fires `error`), which is why
// most video tiles stayed blank. Videos therefore load through fetch(), poll
// while the backend queues/renders, and keep a small blob-URL cache so folder
// switches and cinematic/compact toggles are instant.
const _FM_THUMB_MAX = 4;
const _FM_VID_RETRY_MAX = 10;
const _FM_VID_CACHE_MAX = 300;
const _thumbQueue = [];
const _fmVideoThumbCache = new Map();   // request URL → blob: URL
let _thumbActive = 0;
let _thumbObserver = null;

export function _fmPumpThumbs() {
    // While a film is playing, thumbnail work must not compete for CPU/disk
    // (8K decodes on a loaded NAS are exactly what makes the next film stall).
    // Pending tiles keep their data-* attributes and resume on player close.
    if (_videoPlayer.open) return;
    while (_thumbActive < _FM_THUMB_MAX && _thumbQueue.length) {
        const img = _thumbQueue.shift();
        if (!img || !img.isConnected || !img.dataset) continue;
        if (img.dataset.vidSrc) {
            const url = img.dataset.vidSrc;
            delete img.dataset.vidSrc;
            _thumbActive++;
            _fmLoadVideoThumb(img, url).finally(() => {
                _thumbActive = Math.max(0, _thumbActive - 1);
                _fmPumpThumbs();
            });
            continue;
        }
        if (!img.dataset.src) continue;
        const src = img.dataset.src;
        delete img.dataset.src;
        _thumbActive++;
        const done = () => { _thumbActive = Math.max(0, _thumbActive - 1); _fmPumpThumbs(); };
        img.addEventListener('load', done, { once: true });
        img.addEventListener('error', () => {
            // Broken source (or the server denied it) — keep the tile tidy.
            const wrap = img.closest('.fm-file-thumb-wrap');
            if (wrap) wrap.classList.add('fm-thumb-missing');
            done();
        }, { once: true });
        img.src = src;
    }
}

function _fmRememberVideoThumb(url, blobUrl) {
    if (_fmVideoThumbCache.size >= _FM_VID_CACHE_MAX) {
        const oldest = _fmVideoThumbCache.keys().next().value;
        const old = _fmVideoThumbCache.get(oldest);
        _fmVideoThumbCache.delete(oldest);
        try { URL.revokeObjectURL(old); } catch { /* already revoked */ }
    }
    _fmVideoThumbCache.set(url, blobUrl);
}

async function _fmLoadVideoThumb(img, url) {
    // Playback started before this tile was pumped — keep it queued.
    if (_videoPlayer.open) { if (img.isConnected) img.dataset.vidSrc = url; return; }
    const cached = _fmVideoThumbCache.get(url);
    if (cached) { if (img.isConnected) img.src = cached; return; }
    for (let attempt = 0; attempt <= _FM_VID_RETRY_MAX && img.isConnected; attempt++) {
        if (_videoPlayer.open) {
            // Stop polling during playback; the tile retries when the player closes.
            if (img.isConnected) img.dataset.vidSrc = url;
            return;
        }
        let resp = null;
        try { resp = await apiFetch(url); } catch { resp = null; }
        if (resp && resp.ok) {
            const blob = await resp.blob().catch(() => null);
            if (!blob || !blob.size) break;
            const blobUrl = URL.createObjectURL(blob);
            // Keep the generic fallback out of the cache so a fixed file can
            // render again on the next visit without a page reload.
            if (blob.type !== 'image/svg+xml') _fmRememberVideoThumb(url, blobUrl);
            if (img.isConnected) img.src = blobUrl;
            return;
        }
        if (resp && resp.status !== 202 && resp.status !== 429) break;  // real failure
        if (resp) { try { await resp.body?.cancel(); } catch { /* body already consumed */ } }
        // The server renders in the background; short polls keep the UI responsive.
        const secs = resp ? parseInt(resp.headers.get('Retry-After') || '2', 10) : 2;
        const waitMs = Math.min(5000, (Number.isFinite(secs) && secs > 0 ? secs : 2) * 1000);
        await new Promise(r => setTimeout(r, waitMs));
    }
    if (img.isConnected) {
        const wrap = img.closest('.fm-file-thumb-wrap');
        if (wrap) wrap.classList.add('fm-thumb-missing');
    }
}

export function _fmObserveThumbs(container) {
    const imgs = container.querySelectorAll('img[data-src], img[data-vid-src]');
    if (!imgs.length) return;
    if (!('IntersectionObserver' in window)) {
        imgs.forEach(i => _thumbQueue.push(i));
        _fmPumpThumbs();
        return;
    }
    if (!_thumbObserver) {
        _thumbObserver = new IntersectionObserver((entries) => {
            for (const e of entries) {
                if (!e.isIntersecting) continue;
                _thumbObserver.unobserve(e.target);
                _thumbQueue.push(e.target);
            }
            _fmPumpThumbs();
        }, { rootMargin: '400px 0px' });
    }
    imgs.forEach(i => _thumbObserver.observe(i));
}

function _getFileKind(file) {
    if (file.is_dir) return 'Folder';
    if (file.file_type === 'image') return 'Image';
    if (file.file_type === 'video') return 'Video';
    if (file.file_type === 'audio') return 'Audio';
    if (file.file_type === 'document') return 'Document';
    if (file.file_type === 'text') return 'Text';
    if (file.file_type === 'archive') return 'Archive';
    if (file.file_type === 'code') return 'Code';
    const ext = file.name ? '.' + file.name.toLowerCase().split('.').pop() : '';
    if (ext === '.pdf') return 'PDF';
    if (ext === '.sh' || ext === '.bash') return 'Script';
    return 'File';
}

export function fmRenderListView(container, files, path, state) {
    container.classList.remove('fm-grid');
    container.removeAttribute('role');  // a <table> carries its own semantics
    container.removeAttribute('aria-multiselectable');
    if (state) state._fileMeta = new Map(files.map(f => [f.name, f]));
    _fmSyncSortUI(container.closest('.fm-container'));  // table must not be a grid item (width:100% collapses otherwise)
    if (files.length === 0) { container.innerHTML = _FM_EMPTY_STATE_HTML; return; }
    let html = `<table class="fm-list-table"><thead><tr>
        <th class="fm-col-name" data-action="fm-sort-col" data-col="name" style="cursor:pointer;">Name${state.sortCol === 'name' ? (state.sortAsc ? ' ↑' : ' ↓') : ''}</th>
        <th class="fm-col-size" data-action="fm-sort-col" data-col="size" style="cursor:pointer;">Size${state.sortCol === 'size' ? (state.sortAsc ? ' ↑' : ' ↓') : ''}</th>
        <th class="fm-col-kind" data-action="fm-sort-col" data-col="kind" style="cursor:pointer;">Kind${state.sortCol === 'kind' ? (state.sortAsc ? ' ↑' : ' ↓') : ''}</th>
        <th class="fm-col-date" data-action="fm-sort-col" data-col="date" style="cursor:pointer;">Modified${state.sortCol === 'date' ? (state.sortAsc ? ' ↑' : ' ↓') : ''}</th>
        <th class="fm-col-owner" style="cursor:default;" title="File owner">Owner</th>
        <th class="fm-col-perm" style="cursor:default;" title="Permission bits (octal)">Perm</th>
    </tr></thead><tbody>`;
    if (path !== '/' && path !== '') { const pp = path.substring(0, path.lastIndexOf('/')) || '/'; html += `<tr data-action="fm-navigate" data-path="${escapeAttr(pp)}"><td class="fm-col-name"><span><span class="fm-list-ic">${getFileIcon('..', 'dir')}</span><span style="color: var(--text-2);">..</span></span></td><td class="fm-col-size">—</td><td class="fm-col-kind" style="color: var(--text-3);">Parent folder</td><td class="fm-col-date" style="color: var(--text-3);">—</td><td class="fm-col-owner">—</td><td class="fm-col-perm">—</td></tr>`; }
    const sorted = _fmSortFiles(files, state);
    for (const f of sorted) { const sel = state.selected.has(f.name); const star = _fmIsFavorite(f.path) ? `<span class="fm-item-star" title="Favorite">${uiIcon('star', ICON_SIZES.md)}</span>` : ''; const tip = f.is_dir ? `${f.name} — Folder` : `${f.name} — ${formatBytes(f.size || 0)}${f.modified ? ' · ' + _fmFullDate(f.modified) : ''}`; html += `<tr class="fm-list-row ${sel ? 'selected' : ''}" draggable="true" title="${escapeAttr(tip)}" data-name="${escapeAttr(f.name)}" data-isdir="${f.is_dir}" data-path="${escapeAttr(f.path||'')}" data-action="fm-select" data-dblclick-action="fm-open" data-contextmenu-action="fm-item-context"><td class="fm-col-name"><span><span class="fm-list-ic">${getFileIcon(f.name, f.is_dir ? 'dir' : 'file')}${star}</span><span class="fm-file-name-inline" style="color:${sel ? 'var(--fm-accent)' : ''};">${escapeHtml(f.name)}</span></span></td><td class="fm-col-size" style="font-family:monospace;color: var(--text-2);">${f.is_dir ? '—' : formatBytes(f.size || 0)}</td><td class="fm-col-kind" style="color: var(--text-3);font-size:11px;">${_getFileKind(f)}</td><td class="fm-col-date" style="color: var(--text-2);">${f.modified ? _fmFullDate(f.modified) : '—'}</td><td class="fm-col-owner" title="${escapeAttr(f.owner ? (f.owner + (f.group ? ':' + f.group : '')) : '')}">${escapeHtml(f.owner || '—')}</td><td class="fm-col-perm">${escapeHtml(f.permissions || '—')}</td></tr>`; }
    html += '</tbody></table>'; container.innerHTML = html || _FM_EMPTY_STATE_HTML;
}

export function fmSortBy(col) {
    const root = _getActiveFmRoot();
    if (!root) return;
    const state = _getFmStateForRoot(root);
    if (!state) return;
    if (state.sortCol === col) state.sortAsc = !state.sortAsc;
    else { state.sortCol = col; state.sortAsc = true; }
    _fmSaveSortPref(state);
    fmLoad(undefined, root);
}

const _FM_SORT_LABELS = { name: 'Name', size: 'Size', kind: 'Kind', date: 'Date Modified' };

function _fmSyncSortUI(root) {
    if (!root || !root.querySelector) return;
    const st = _getFmStateForRoot(root); if (!st) return;
    const col = st.sortCol || 'name';
    const asc = st.sortAsc !== false;
    const btn = root.querySelector('[data-testid="fm-sort-btn"]');
    if (btn) btn.title = `Sort by: ${_FM_SORT_LABELS[col] || col} — ${asc ? 'ascending' : 'descending'} (click to change)`;
}

// ── Sort popup menu (macOS Finder style) ─────────────────────────────
let _fmOpenSortMenu = null;

export function _fmCloseSortMenu() {
    if (!_fmOpenSortMenu) return;
    const { el, cleanup } = _fmOpenSortMenu;
    _fmOpenSortMenu = null;
    try { el.remove(); } catch {}
    if (cleanup) cleanup();
}

export function fmToggleSortMenu(e, actionEl) {
    e.stopPropagation();
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (_fmOpenSortMenu && _fmOpenSortMenu.root === root) { _fmCloseSortMenu(); return; }
    _fmCloseSortMenu();
    _closeContextMenu();  // never show both menus at once
    const btn = actionEl || e.target;
    const col = state.sortCol || 'name';
    const asc = state.sortAsc !== false;
    const check = svgIcon('<polyline points="20,6 9,17 4,12"/>', 13);
    const menu = document.createElement('div');
    menu.className = 'fm-context-menu fm-sort-menu';
    menu.setAttribute('data-testid', 'fm-sort-menu');
    menu.innerHTML = Object.keys(_FM_SORT_LABELS).map(v =>
        `<button class="fm-ctx-item" data-col="${v}"><span class="fm-ctx-ic">${col === v ? check : ''}</span><span>${_FM_SORT_LABELS[v]}</span></button>`).join('') +
        '<div class="fm-ctx-sep"></div>' +
        `<button class="fm-ctx-item" data-dir="asc"><span class="fm-ctx-ic">${asc ? check : ''}</span><span>Ascending</span></button>` +
        `<button class="fm-ctx-item" data-dir="desc"><span class="fm-ctx-ic">${!asc ? check : ''}</span><span>Descending</span></button>`;
    document.body.appendChild(menu);
    const r = btn.getBoundingClientRect();
    menu.style.left = Math.max(8, Math.min(r.left, window.innerWidth - menu.offsetWidth - 8)) + 'px';
    let top = r.bottom + 6;
    if (top + menu.offsetHeight > window.innerHeight - 8) top = Math.max(8, r.top - menu.offsetHeight - 6);
    menu.style.top = top + 'px';
    const onClickOut = (ev) => { if (!menu.contains(ev.target) && !btn.contains(ev.target)) _fmCloseSortMenu(); };
    const onKey = (ev) => { if (ev.key === 'Escape') _fmCloseSortMenu(); };
    document.addEventListener('mousedown', onClickOut, true);
    document.addEventListener('keydown', onKey, true);
    menu.querySelectorAll('[data-col]').forEach(b => b.addEventListener('click', () => {
        state.sortCol = b.dataset.col;  // keep current direction (Finder behavior)
        _fmSaveSortPref(state);
        fmLoad(undefined, root); _fmSyncSortUI(root); _fmCloseSortMenu();
    }));
    menu.querySelectorAll('[data-dir]').forEach(b => b.addEventListener('click', () => {
        state.sortAsc = b.dataset.dir === 'asc';
        _fmSaveSortPref(state);
        fmLoad(undefined, root); _fmSyncSortUI(root); _fmCloseSortMenu();
    }));
    _fmOpenSortMenu = { el: menu, root, cleanup: () => { document.removeEventListener('mousedown', onClickOut, true); document.removeEventListener('keydown', onKey, true); } };
};

function _fmSortFiles(files, state) {
    const col = (state && state.sortCol) || 'name';
    const dir = (state && state.sortAsc === false) ? -1 : 1;
    return [...files].sort((a, b) => {
        // Folders always group above files (matches the backend listing and
        // every mainstream file manager), regardless of the sort column.
        if (!!a.is_dir !== !!b.is_dir) return a.is_dir ? -1 : 1;
        let va, vb;
        if (col === 'size') { va = a.size || 0; vb = b.size || 0; }
        else if (col === 'date') { va = new Date(a.modified || 0).getTime(); vb = new Date(b.modified || 0).getTime(); }
        else if (col === 'kind') { va = _getFileKind(a) + '\u0001' + a.name.toLowerCase(); vb = _getFileKind(b) + '\u0001' + b.name.toLowerCase(); return dir * (va < vb ? -1 : va > vb ? 1 : 0); }
        else { va = a.name.toLowerCase(); vb = b.name.toLowerCase(); }
        if (typeof va === 'number') return dir * (va - vb) || (a.name.toLowerCase() < b.name.toLowerCase() ? -1 : 1);
        return dir * (va < vb ? -1 : va > vb ? 1 : 0);
    });
}
