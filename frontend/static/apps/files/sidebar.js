// EthOS NAS — File Manager favorites/shared sidebar + drawer/touch wiring
// (extracted from apps/files.js, #245). Owns the Quick Access / Favorites /
// Shared sidebar rendering (SIDEBAR_FAVORITES, _fmFavoritesHtml, _fmSharedHtml,
// fmRenderSidebar), the per-user bookmark state and its API calls (_fmIsFavorite,
// fmLoadFavorites, fmToggleFavorite, …) plus the phone-layout drawer and touch
// wiring (toggleSidebar, _fmWireTouch). The import cycle with ../files.js is
// safe: every binding imported from files.js is only read inside function
// bodies, never at module-evaluation time (same pattern as files/dnd.js).
import { escapeAttr, escapeHtml, hexToRgb } from '../../core/utils.js';
import { apiFetch } from '../../core/api.js';
import { fetchIncoming } from '../../core/sharing-ui.js';
import { addNotification } from '../../core/notification-center.js';
import { uiIcon } from '../../core/icons.js';
import {
    svgIcon, _fmIsAdmin, _fmNonAdminStart, _getActiveFmRoot, _getFmStateForRoot,
    _fmIsNarrow, _fmTapOpens, FM_LONG_PRESS_MS,
    fmShowItemContextMenu, fmShowBackgroundContextMenu, fmOpenItem,
} from '../files.js';

// ── Sidebar config ──
const SIDEBAR_FAVORITES = [
    { path: '/', label: 'Root', iconPath: '<rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>', iconColor: '#5b9aff' },
    { path: '/home', label: 'Home', iconPath: '<path d="M3 9l9-7 9 7v11a2 2 0 01-2 2H5a2 2 0 01-2-2z"/><polyline points="9,22 9,12 15,12 15,22"/>', iconColor: '#22c55e' },
];

// ── Bookmarks / Favorites (persisted per-user via /api/files/favorites) ──────
let _fmFavorites = [];        // [{ path, name, exists }]
let _fmFavSet = new Set();    // set of bookmarked paths for O(1) lookup
let _fmFavsLoaded = false;
let _pendingFmPath = null;    // path to open in a newly created FM window
let _fmShared = [];           // received path grants [{id, owner, resource, label}]
let _fmSharedLoaded = false;

const FM_STAR_PATH = '<path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01z"/>';

export function _fmIsFavorite(p) { return _fmFavSet.has(p); }

export async function fmLoadFavorites() {
    try {
        const resp = await apiFetch('/api/files/favorites');
        if (!resp.ok) return;
        const data = await resp.json();
        _fmFavorites = data.favorites || [];
        _fmFavSet = new Set(_fmFavorites.map(f => f.path));
        _fmFavsLoaded = true;
        _renderAllFmFavorites();
    } catch { /* non-fatal — bookmarks are optional */ }
}

function _fmFavoritesHtml(activePath) {
    if (!_fmFavsLoaded) return '<div class="fm-sidebar-item fm-empty">Loading…</div>';
    if (_fmFavorites.length === 0) return '<div class="fm-sidebar-item fm-empty">Right-click a folder → Add to Favorites</div>';
    return _fmFavorites.map(f => {
        const active = f.path === activePath ? 'active' : '';
        // The API prunes deleted folders; the only `exists:false` entries left
        // are favorites on removable media whose volume is currently offline.
        const missing = f.exists === false ? 'fm-fav-missing' : '';
        const offline = f.exists === false ? ' (not mounted)' : '';
        return `<div class="fm-sidebar-item ${active} ${missing}" data-path="${escapeAttr(f.path)}" data-action="fm-navigate" title="${escapeAttr(f.path)}${offline}"><span class="fm-sidebar-icon" style="background:rgba(245,181,63,0.14);color:#f5b53f;">${svgIcon(FM_STAR_PATH, 16)}</span><span>${escapeHtml(f.name)}</span></div>`;
    }).join('');
}

function _fmSharedHtml(activePath) {
    if (!_fmSharedLoaded) return '<div class="fm-sidebar-item fm-empty">Loading…</div>';
    if (!_fmShared.length) return '<div class="fm-sidebar-item fm-empty">Nothing shared with you</div>';
    const rows = _fmShared.slice(0, 20).map((grant) => {
        const path = grant.resource || '';
        const active = activePath === path || (activePath || '').startsWith(path + '/') ? 'active' : '';
        const label = grant.label || path.split('/').filter(Boolean).pop() || path;
        return `<div class="fm-sidebar-item ${active}" data-path="${escapeAttr(path)}" data-action="fm-navigate" title="${escapeAttr(grant.owner + ' · ' + path)}"><span class="fm-sidebar-icon" style="background:rgba(45,212,191,0.14);color:#2dd4bf;">${svgIcon('<circle cx="9" cy="8" r="3"/><path d="M3.5 20c0-3 2.5-5 5.5-5s5.5 2 5.5 5"/><circle cx="17.5" cy="9" r="2.5"/><path d="M14.8 14.6c2.9-.4 5.2 1.6 5.2 4.4"/>', 16)}</span><span>${escapeHtml(label)}</span></div>`;
    }).join('');
    return rows;
}

export async function fmLoadShared() {
    try {
        _fmShared = await fetchIncoming('path');
    } catch {
        _fmShared = [];
    } finally {
        _fmSharedLoaded = true;
        document.querySelectorAll('[data-fm-win]').forEach((root) => { fmRenderSidebar(root); });
    }
}

function _renderAllFmFavorites() {
    document.querySelectorAll('.fm-container').forEach(root => {
        const el = root.querySelector('.fm-sidebar-favs');
        if (!el) return;
        const state = _getFmStateForRoot(root);
        el.innerHTML = _fmFavoritesHtml(state ? state.path : '/');
    });
}

// Update star badges on already-rendered grid/list items without a full reload
function _refreshFmStarBadges(root) {
    if (!root) return;
    root.querySelectorAll('.fm-file-item, .fm-list-row').forEach(el => {
        const p = el.getAttribute('data-path');
        if (!p) return;
        const fav = _fmIsFavorite(p);
        let star = el.querySelector('.fm-item-star');
        if (fav && !star) {
            star = document.createElement('span');
            star.className = 'fm-item-star';
            star.innerHTML = uiIcon('star', 13);
            (el.querySelector('.fm-list-ic') || el).appendChild(star);
        } else if (!fav && star) {
            star.remove();
        }
    });
}

export async function fmToggleFavorite(path) {
    const starred = !_fmIsFavorite(path);
    try {
        const resp = await apiFetch('/api/files/favorites', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path, starred }) });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        addNotification(starred ? `Added to Favorites: ${path}` : `Removed from Favorites: ${path}`, 'success');
    } catch (e) { addNotification(e.message, 'error'); return; }
    await fmLoadFavorites();
    const root = _getActiveFmRoot();
    if (root) {
        _refreshFmStarBadges(root);
        const st = _getFmStateForRoot(root);
        const starBtn = root.querySelector('[data-testid="fm-star-btn"]');
        if (starBtn && st && path === st.path) starBtn.classList.toggle('active', starred);
    }
}

export function fmToggleCurrentFolderFavorite() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    fmToggleFavorite(state.path);
}

export function fmOpenInNewWindow(path) {
    _pendingFmPath = path || '/';
    window.openApp('files');
}

// files.js window setup consumes the pending path (set by "Open in New Window"
// or core/app-links.js); ES-module bindings are read-only across the import
// cycle, so it goes through these two helpers instead of direct assignment.
export function fmSetPendingPath(p) { _pendingFmPath = p || '/'; }
export function fmConsumePendingPath() { const p = _pendingFmPath; _pendingFmPath = null; return p; }

export function toggleSidebar() {
    const root = _getActiveFmRoot(); if (!root) return;
    const sb = root.querySelector('.fm-sidebar'); if (!sb) return;
    if (_fmIsNarrow()) {
        // Phone layout (#35): the sidebar is an off-canvas drawer, not a column.
        const open = sb.classList.toggle('drawer-open');
        _fmSetDrawerBackdrop(root, open);
        return;
    }
    _fmCloseDrawer(root);
    sb.classList.toggle('collapsed');
}

function _fmSetDrawerBackdrop(root, open) {
    if (!root) return;
    let bd = root.querySelector('.fm-drawer-backdrop');
    if (open && !bd) {
        bd = document.createElement('div');
        bd.className = 'fm-drawer-backdrop';
        bd.setAttribute('data-testid', 'fm-drawer-backdrop');
        bd.addEventListener('click', () => _fmCloseDrawer(root));
        root.appendChild(bd);
    } else if (!open && bd) {
        bd.remove();
    }
}

function _fmCloseDrawer(root) {
    if (!root) return;
    const sb = root.querySelector('.fm-sidebar');
    if (sb) sb.classList.remove('drawer-open');
    _fmSetDrawerBackdrop(root, false);
}

// ── Touch support (#35): long-press → context menu, single tap → open ────────
// Phones have no right-click: a ~450 ms hold raises the same menu as a
// right-click, and a quick tap opens the item on narrow viewports or any
// touch-primary device (#228 — mouse devices keep click-to-select /
// double-click-to-open). Delegation on .fm-content survives grid/list re-renders.
export function _fmWireTouch(root) {
    const content = root.querySelector('.fm-content');
    if (!content || content.dataset.fmTouchWired === '1') return;
    content.dataset.fmTouchWired = '1';

    let timer = null, startX = 0, startY = 0, startTarget = null;
    let moved = false, longPressed = false;
    const clearTimer = () => { if (timer) { clearTimeout(timer); timer = null; } };
    const itemFrom = (el) => (el && el.closest ? el.closest('.fm-file-item, .fm-list-row') : null);
    const isDirOf = (el) => {
        const d = el.getAttribute('data-isdir') ?? el.getAttribute('data-isDir');
        return d === 'true' || d === true;
    };

    content.addEventListener('touchstart', (e) => {
        if (e.touches.length !== 1) { clearTimer(); return; }
        const t = e.touches[0];
        startX = t.clientX; startY = t.clientY; startTarget = e.target;
        moved = false; longPressed = false;
        clearTimer();
        timer = setTimeout(() => {
            timer = null;
            longPressed = true;
            const itemEl = itemFrom(startTarget);
            if (itemEl) {
                const name = itemEl.dataset.name || '';
                if (!name || name === '..') return;
                fmShowItemContextMenu(
                    { clientX: startX, clientY: startY, preventDefault() {}, stopPropagation() {} },
                    itemEl.dataset.path || '', name, isDirOf(itemEl));
            } else {
                fmShowBackgroundContextMenu(
                    { clientX: startX, clientY: startY, target: startTarget, preventDefault() {}, stopPropagation() {} },
                    root);
            }
        }, FM_LONG_PRESS_MS);
    }, { passive: true });

    content.addEventListener('touchmove', (e) => {
        const t = e.touches[0];
        if (!t) return;
        if (Math.abs(t.clientX - startX) > 10 || Math.abs(t.clientY - startY) > 10) { moved = true; clearTimer(); }
    }, { passive: true });

    content.addEventListener('touchend', (e) => {
        clearTimer();
        if (longPressed || moved) return;
        if (!_fmTapOpens()) return;   // mouse devices keep dblclick-to-open (#228)
        const itemEl = itemFrom(startTarget);
        if (!itemEl) return;
        const name = itemEl.dataset.name || '';
        if (!name || name === '..') return;
        // Cancel the synthetic click/selection that would follow the tap —
        // otherwise fmSelectItem runs against the *new* listing after a
        // folder navigation, and double-tap zoom can fire a second open.
        e.preventDefault();
        fmOpenItem(name, isDirOf(itemEl));
    });

    content.addEventListener('touchcancel', clearTimer);

    // Drawer (#35): navigating from the sidebar closes it again.
    const sb = root.querySelector('.fm-sidebar');
    if (sb && !sb.dataset.fmDrawerWired) {
        sb.dataset.fmDrawerWired = '1';
        sb.addEventListener('click', (e) => {
            if (_fmIsNarrow() && e.target.closest('.fm-sidebar-item[data-path], .fm-trash-drop')) _fmCloseDrawer(root);
        });
    }
}

export async function fmRenderSidebar(root) {
    const activeRoot = root || _getActiveFmRoot(); if (!activeRoot) return;
    const favsEl = activeRoot.querySelector('.fm-sidebar-favorites'), usbEl = activeRoot.querySelector('.fm-sidebar-usb'), devsEl = activeRoot.querySelector('.fm-sidebar-devices');
    if (!favsEl) return; const state = _getFmStateForRoot(activeRoot); if (!state) return;

    // Dynamic bookmarks (persisted per-user via /api/files/favorites)
    const bookmarksEl = activeRoot.querySelector('.fm-sidebar-favs');
    if (bookmarksEl) bookmarksEl.innerHTML = _fmFavoritesHtml(state.path);

    // Received shares (view-only) — click navigates into the granted path.
    const sharedEl = activeRoot.querySelector('.fm-sidebar-shared');
    if (sharedEl) sharedEl.innerHTML = _fmSharedHtml(state.path);

    // Root quick-access is admin-only; Home must point at the caller's real home —
    // '/home' itself is outside a non-admin's scope and would 403 (#91).
    favsEl.innerHTML = SIDEBAR_FAVORITES.filter(f => f.path !== '/' || _fmIsAdmin()).map(f => {
        const p = (!_fmIsAdmin() && f.path === '/home') ? _fmNonAdminStart() : f.path;
        const act = p === state.path ? 'active' : '';
        return `<div class="fm-sidebar-item ${act}" data-path="${escapeAttr(p)}" data-action="fm-navigate"><span class="fm-sidebar-icon" style="background:rgba(${hexToRgb(f.iconColor)},0.12);color:${f.iconColor};">${svgIcon(f.iconPath, 16)}</span><span>${f.label}</span></div>`;
    }).join('');

    try { const r = await apiFetch('/api/storage/usb'); if (r.ok) { const d = await r.json(); let usbHtml = ''; if (d.usb_devices && d.usb_devices.length > 0) for (const ud of d.usb_devices) { const np = ud.mountpoint || null; if (!np) continue; const a = state.path === np || state.path.startsWith(np + '/') ? 'active' : ''; usbHtml += `<div class="fm-sidebar-item ${a}" data-path="${escapeAttr(np)}" data-action="fm-navigate" title="${escapeAttr(ud.label || ud.model)} — ${escapeAttr(ud.size)}"><span class="fm-sidebar-icon" style="background:rgba(245,158,11,0.15);color:#f59e0b;">${svgIcon('<circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/>', 16)}</span><span>${escapeHtml(ud.label || ud.model || `${ud.name} (${ud.size})`)}</span></div>`; } if (usbEl) usbEl.innerHTML = usbHtml || '<div class="fm-sidebar-item fm-empty">No USB devices</div>'; } } catch{}

    try { const r2 = await apiFetch('/api/files/search-roots'); if (r2.ok) { const d2 = await r2.json(); let devHtml = ''; for (const m of (d2.roots || [])) { if (!m.path.startsWith('/mnt/') && !m.path.startsWith('/media/')) continue; const a = state.path === m.path || state.path.startsWith(m.path + '/') ? 'active' : ''; const label = (m.label.split(' (')[0] || m.path); devHtml += `<div class="fm-sidebar-item ${a}" data-path="${escapeAttr(m.path)}" data-action="fm-navigate" title="${escapeAttr(m.path)}"><span class="fm-sidebar-icon" style="background:rgba(59,130,246,0.12);color:#3b82f6;">${svgIcon('<path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>', 16)}</span><span>${escapeHtml(label)}</span></div>`; } if (devsEl) devsEl.innerHTML = devHtml || '<div class="fm-sidebar-item fm-empty">No mounts</div>'; } } catch{}
}
