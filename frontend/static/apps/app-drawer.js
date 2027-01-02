// EthOS NAS — App Drawer (Ubuntu/GNOME "Show Applications" style)
// Full-screen app grid with search. Click = open app, drag onto the desktop =
// pin icon, right-click = pin/unpin/favorite/hide. #725: favorites top row,
// manifest-category sections, drag-reorder via the item handle, hidden apps.
// The desktop starts empty — the user manages which icons live on it.

import {
    getVisibleApps, addToDesktop, removeFromDesktop,
    getFavorites, toggleFavorite, getDrawerOrder, setDrawerOrder,
    getHiddenApps, hideApp, unhideApp,
} from '../core/desktop-layout.js';
import { getRegistry, refreshDesktopIcons, setPkgIconData } from '../core/registry.js';
import { getAppIcon } from '../core/app-icons.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { setPackageIdentity } from '../core/window-manager.js';
import { refreshPackageRibbons } from '../core/package-ribbon.js';
import { logWarn } from '../core/logger.js';
import { t, localizePackageField } from '../core/i18n.js';
import { escapeAttr, escapeHtml } from '../core/utils.js';

let _drawerOpen = false;
let _drawerEl = null;
let _searchInput = null;
let _pkgApps = []; // dynamic package apps from Packages, e.g. [{id:'pkg-jellyfin',title,icon}]
let _ctxMenu = null;
let _hiddenExpanded = false; // #725: hidden-apps section state (not persisted)
let _reorderSourceId = '';   // #725: app id currently being drag-reordered
let _lastFocused = null;
let _trapKeydown = null;

// ── App list ─────────────────────────────────────────────────────────────

function _getAllApps() {
    const REG = getRegistry();
    const apps = [];
    for (const key of Object.keys(REG)) apps.push(REG[key]);
    for (const p of _pkgApps) {
        if (p.id && !REG[p.id]) apps.push(p); // pkg apps carry the 'pkg-' prefix
    }
    return apps;
}

export async function refreshDrawerPackages() {
    try {
        const resp = await fetch('/api/packages/desktop-icons');
        if (!resp.ok) return;
        const icons = await resp.json();
        _pkgApps = (Array.isArray(icons) ? icons : []).map(p => ({
            id: 'pkg-' + p.id,
            title: localizePackageField(p, 'name') || p.id,
            // A package's own manifest icon (≤2 chars) is package branding and
            // stays; the generic fallback renders as a core/icons.js glyph (#229).
            icon: (typeof p.icon === 'string' && p.icon.length <= 2) ? p.icon : '',
            iconUrl: typeof p.icon_url === 'string' ? p.icon_url : '',
            // #725: manifest category drives the drawer's auto-categories.
            category: typeof p.category === 'string' ? p.category : '',
            pkg: true,
        }));
        if (_drawerOpen) _renderContent();
    } catch (e) { logWarn('App Drawer: package icons unavailable', e?.message || ''); }
}

// #239 (moved out of app.js): refresh every package-driven surface after
// install/update/uninstall — desktop icons, window headers/taskbar identity,
// the drawer list and the right-edge ribbon. Exposed on window by app.js as
// window.refreshPackageIcons (packages.js cannot import app.js: cycle).
export async function refreshPackageIcons() {
    try {
        const resp = await fetch('/api/packages/desktop-icons');
        if (!resp.ok) return;
        const icons = await resp.json();
        setPkgIconData(icons); // caches + re-renders desktop in pin order
        setPackageIdentity(icons); // window headers/taskbar use the same name + icon
        refreshDrawerPackages(); // keep the App Drawer in sync with Packages
        refreshPackageRibbons().catch(() => {}); // install/update/uninstall may change the ribbon
    } catch (e) { logWarn('App Drawer: package icon refresh failed', e?.message || ''); } // best-effort: dynamic icons are optional
}

function _matchesQuery(app, q) {
    if (!q) return true;
    return app.title.toLowerCase().includes(q) || app.id.toLowerCase().includes(q);
}

// ── DOM ──────────────────────────────────────────────────────────────────

export function initAppDrawer() {
    if (!_drawerEl) _createDrawerDOM();

    // Topbar "Show Applications" button — static element in index.html, bound once.
    const topBtn = document.getElementById('topbar-app-drawer-btn');
    if (topBtn && !topBtn._drawerBound) {
        topBtn.addEventListener('click', toggleDrawer);
        topBtn._drawerBound = true;
    }

    // #215: registry.js dispatches this instead of calling window._closeDrawer.
    if (!document._ethosDrawerCloseBound) {
        document.addEventListener('ethos-close-app-drawer', () => closeDrawer());
        document._ethosDrawerCloseBound = true;
    }

    document.addEventListener('keydown', function onKeyDown(e) {
        if (e.key === 'Escape' && _drawerOpen) closeDrawer();
    });
    document.addEventListener('mousedown', function onMousedown(e) {
        if (!_drawerOpen || !_drawerEl) return;
        if (_ctxMenu && _ctxMenu.contains(e.target)) return;
        if (_drawerEl.contains(e.target)) return;
        if (e.target.closest('#topbar-app-drawer-btn')) return;
        closeDrawer();
    });
}

function _createDrawerDOM() {
    const drawer = document.createElement('div');
    drawer.id = 'appDrawerPanel';
    drawer.setAttribute('data-testid', 'app-drawer-panel');
    drawer.className = 'app-drawer-panel';
    drawer.setAttribute('aria-hidden', 'true');
    drawer.setAttribute('role', 'dialog');
    drawer.setAttribute('aria-modal', 'true');
    drawer.setAttribute('aria-label', t('drawer.label'));
    // pi-lens-ignore: no-inner-html-js -- translated strings escaped (frontend contract)
    drawer.innerHTML =
        `<div class="drawer-search-wrap">` +
        `<input type="text" class="drawer-search" id="appDrawerSearch" data-testid="drawer-search" placeholder="${escapeAttr(t('drawer.search_placeholder'))}" aria-label="${escapeAttr(t('drawer.search_aria'))}" autocomplete="off" spellcheck="false">` +
        '</div>' +
        '<div class="drawer-content" id="appDrawerContent" data-testid="drawer-content"></div>' +
        `<div class="drawer-empty" id="appDrawerEmpty" data-testid="drawer-empty" style="display:none;">${escapeHtml(t('drawer.empty'))}</div>`;
    document.body.appendChild(drawer);
    _drawerEl = drawer;
    _searchInput = drawer.querySelector('#appDrawerSearch');
    _searchInput.addEventListener('input', () => _renderContent(_searchInput.value));
    // Clicking on empty drawer space does nothing (items handle their own clicks)
    drawer.querySelector('.drawer-content').addEventListener('mousedown', (e) => {
        if (e.target === e.currentTarget) e.stopPropagation();
    });
}

export function isDrawerOpen() { return _drawerOpen; }

export function toggleDrawer() {
    if (_drawerOpen) closeDrawer(); else openDrawer();
}

export function openDrawer() {
    if (!_drawerEl) { initAppDrawer(); return; }
    _lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    _drawerOpen = true;
    _drawerEl.classList.add('open');
    _drawerEl.setAttribute('aria-hidden', 'false');
    _renderContent('');
    if (_searchInput) { _searchInput.value = ''; setTimeout(() => _searchInput.focus(), 60); }
    // Trap Tab inside the drawer
    const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
    const _focusables = (box) => [...box.querySelectorAll(FOCUSABLE)].filter(el => el.offsetParent !== null || el === document.activeElement);
    _trapKeydown = (e) => {
        if (e.key === 'Tab') {
            const items = _focusables(_drawerEl);
            if (!items.length) return;
            const first = items[0];
            const last = items[items.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        }
    };
    document.addEventListener('keydown', _trapKeydown, true);
}

export function closeDrawer() {
    _drawerOpen = false;
    if (_ctxMenu) { _ctxMenu.remove(); _ctxMenu = null; }
    if (_drawerEl) { _drawerEl.classList.remove('open'); _drawerEl.setAttribute('aria-hidden', 'true'); }
    if (_trapKeydown) { document.removeEventListener('keydown', _trapKeydown, true); _trapKeydown = null; }
    // Restore focus to the trigger button
    setTimeout(() => {
        const btn = document.getElementById('topbar-app-drawer-btn');
        if (btn && typeof btn.focus === 'function') { btn.focus(); }
        else if (_lastFocused && _lastFocused.isConnected && typeof _lastFocused.focus === 'function') { _lastFocused.focus(); }
        _lastFocused = null;
    }, 0);
}
// ── #725: categories, ordering, sections ─────────────────────────────────

// Core apps have no manifest — map them onto the same category vocabulary the
// package manifests use (`category` field), so both groups render consistently.
const CORE_APP_CATEGORIES = {
    overview: 'system', services: 'system', settings: 'system', trash: 'system',
    cron: 'system', packages: 'system',
    storage: 'storage', files: 'storage', 'shared-links': 'storage', sharing: 'storage',
    network: 'network',
    security: 'security', audit: 'security',
    processes: 'monitoring', logs: 'monitoring', smart: 'monitoring',
    terminal: 'tools', search: 'tools',
};
const CATEGORY_ORDER = ['system', 'storage', 'network', 'security', 'monitoring',
                        'media', 'productivity', 'tools', 'automation', 'backup'];
const CATEGORY_LABELS = {
    system: 'drawer.category.system', storage: 'drawer.category.storage', network: 'drawer.category.network',
    security: 'drawer.category.security', monitoring: 'drawer.category.monitoring', media: 'drawer.category.media',
    productivity: 'drawer.category.productivity', tools: 'drawer.category.tools',
    automation: 'drawer.category.automation', backup: 'drawer.category.backup',
};

function _appCategory(app) {
    if (app.pkg) return (typeof app.category === 'string' && app.category) ? app.category : 'other';
    return CORE_APP_CATEGORIES[app.id] || 'other';
}

/** Stable-sort apps by the user's drawer_order; unknown ids keep registry order. */
function _orderedApps(apps) {
    const order = getDrawerOrder();
    if (!order.length) return apps;
    const idx = new Map();
    order.forEach((id, i) => idx.set(id, i));
    return [...apps].sort((a, b) => {
        const ia = idx.has(a.id) ? idx.get(a.id) : Number.MAX_SAFE_INTEGER;
        const ib = idx.has(b.id) ? idx.get(b.id) : Number.MAX_SAFE_INTEGER;
        return ia - ib;
    });
}

function _sectionHeader(label, key) {
    const h = document.createElement('div');
    h.className = 'drawer-section';
    h.setAttribute('data-testid', `drawer-section-${key}`);
    h.textContent = label;
    return h;
}

/** Move `sourceId` next to `targetId` in the persisted drawer sequence. */
function _reorderDrawerApp(sourceId, targetId, before) {
    const seq = _orderedApps(_getAllApps()).map(a => a.id);
    const from = seq.indexOf(sourceId);
    if (from < 0) return;
    seq.splice(from, 1);
    let ti = seq.indexOf(targetId);
    if (ti < 0) ti = seq.length - 1;
    seq.splice(before ? ti : ti + 1, 0, sourceId);
    setDrawerOrder(seq);
    _renderContent(_searchInput ? _searchInput.value : '');
}

function _renderContent(query) {
    if (!_drawerEl) return;
    const content = _drawerEl.querySelector('#appDrawerContent');
    const empty = _drawerEl.querySelector('#appDrawerEmpty');
    if (!content) return;

    const q = (query || '').trim().toLowerCase();
    const pinned = getVisibleApps();
    const favorites = getFavorites();
    const hidden = getHiddenApps();

    const allApps = _getAllApps();
    const matches = _orderedApps(allApps.filter(a => !hidden.includes(a.id)))
        .filter(a => _matchesQuery(a, q));
    const hiddenMatches = _orderedApps(allApps.filter(a => hidden.includes(a.id)))
        .filter(a => _matchesQuery(a, q));

    content.innerHTML = '';
    const frag = document.createDocumentFragment();

    if (!q) {
        // Favorites top row — favorites are excluded from the category sections
        // so every app appears exactly once (#725).
        const favApps = matches.filter(a => favorites.includes(a.id));
        if (favApps.length) {
            frag.appendChild(_sectionHeader(t('drawer.favorites'), 'favorites'));
            for (const app of favApps) {
                frag.appendChild(_createDrawerItem(app, pinned.includes(app.id), true, false));
            }
        }
        const byCat = new Map();
        for (const app of matches) {
            if (favorites.includes(app.id)) continue;
            const cat = _appCategory(app);
            if (!byCat.has(cat)) byCat.set(cat, []);
            byCat.get(cat).push(app);
        }
        const cats = [...byCat.keys()].sort((a, b) => {
            const ia = CATEGORY_ORDER.indexOf(a);
            const ib = CATEGORY_ORDER.indexOf(b);
            return (ia < 0 ? CATEGORY_ORDER.length : ia) - (ib < 0 ? CATEGORY_ORDER.length : ib);
        });
        for (const cat of cats) {
            frag.appendChild(_sectionHeader(CATEGORY_LABELS[cat] ? t(CATEGORY_LABELS[cat]) : cat, cat));
            for (const app of byCat.get(cat)) {
                frag.appendChild(_createDrawerItem(app, pinned.includes(app.id), false, false));
            }
        }
        // Hidden apps — collapsed section, click the header to expand/restore.
        if (hiddenMatches.length) {
            const head = _sectionHeader(t('drawer.hidden', { count: hiddenMatches.length }), 'hidden');
            head.classList.add('drawer-section-toggle');
            head.title = _hiddenExpanded ? t('drawer.toggle_collapse') : t('drawer.toggle_expand');
            head.addEventListener('click', () => { _hiddenExpanded = !_hiddenExpanded; _renderContent(query); });
            frag.appendChild(head);
            if (_hiddenExpanded) {
                for (const app of hiddenMatches) {
                    frag.appendChild(_createDrawerItem(app, pinned.includes(app.id), false, true));
                }
            }
        }
    } else {
        // Search: flat results grid (existing UX), favorites keep their star.
        for (const app of matches) {
            frag.appendChild(_createDrawerItem(app, pinned.includes(app.id), favorites.includes(app.id), false));
        }
        if (hiddenMatches.length && _hiddenExpanded) {
            for (const app of hiddenMatches) {
                frag.appendChild(_createDrawerItem(app, pinned.includes(app.id), false, true));
            }
        }
    }

    content.appendChild(frag);

    if (empty) empty.style.display = (matches.length || hiddenMatches.length) ? 'none' : '';
}

function _createDrawerItem(app, isPinnedToDesktop, isFav, isHiddenApp) {
    const item = document.createElement('div');
    item.className = 'drawer-item'
        + (isPinnedToDesktop ? ' pinned' : '')
        + (isFav ? ' favorite' : '')
        + (isHiddenApp ? ' hidden-app' : '');
    item.setAttribute('data-testid', `drawer-item-${app.id}`);
    if (isFav) item.setAttribute('data-favorite', '1');
    item.title = app.title;
    item.tabIndex = 0;
    // Drag-to-desktop is the default; the handle (#725) arms in-drawer reorder.
    item.draggable = true;

    // Drag → drop on desktop pins the icon; from the handle → reorder in drawer
    item.addEventListener('dragstart', function(e) {
        if (item.dataset.reorder === '1') {
            e.dataTransfer.setData('application/x-ethos-reorder', app.id);
            e.dataTransfer.effectAllowed = 'move';
        } else {
            e.dataTransfer.setData('text/plain', app.id);
            e.dataTransfer.effectAllowed = 'copyMove';
            // Fade the drawer so the desktop (drop target) is visible underneath
            if (_drawerEl) _drawerEl.classList.add('drag-fade');
        }
        item.classList.add('dragging');
    });
    item.addEventListener('dragover', function(e) {
        if (!_drawerEl || !_drawerEl.classList.contains('reorder-drag')) return;
        if (app.id === _reorderSourceId) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        const rect = item.getBoundingClientRect();
        const before = e.clientX < rect.left + rect.width / 2;
        item.classList.toggle('drop-before', before);
        item.classList.toggle('drop-after', !before);
    });
    item.addEventListener('dragleave', function() {
        item.classList.remove('drop-before', 'drop-after');
    });
    item.addEventListener('drop', function(e) {
        const srcId = e.dataTransfer.getData('application/x-ethos-reorder');
        if (!srcId || srcId === app.id) return;
        e.preventDefault();
        e.stopPropagation();
        const rect = item.getBoundingClientRect();
        const before = e.clientX < rect.left + rect.width / 2;
        _reorderDrawerApp(srcId, app.id, before);
    });
    item.addEventListener('dragend', function() {
        item.classList.remove('dragging', 'drop-before', 'drop-after');
        delete item.dataset.reorder;
        if (_drawerEl) _drawerEl.classList.remove('drag-fade', 'reorder-drag');
        _reorderSourceId = '';
    });

    // Click → open the app
    item.addEventListener('click', function() {
        delete item.dataset.reorder;
        closeDrawer();
        if (window.openApp) window.openApp(app.id);
    });

    // Right-click → pin/unpin/favorite/hide context menu
    item.addEventListener('contextmenu', function(e) {
        e.preventDefault();
        e.stopPropagation();
        _showItemCtx(e.clientX, e.clientY, app, isHiddenApp);
    });

    const icon = document.createElement('div');
    icon.className = 'drawer-item-icon';
    const ic = getAppIcon(app.id, 32);
    if (app.pkg && app.iconUrl) {
        icon.style.background = 'transparent';
        const img = document.createElement('img');
        img.src = app.iconUrl;
        img.alt = '';
        img.style.cssText = 'width:100%;height:100%;object-fit:cover;display:block;';
        icon.appendChild(img);
    } else if (ic) { icon.style.background = ic.gradient; icon.style.color = '#fff'; icon.innerHTML = ic.svg; }
    else if (app.pkg && app.icon) { icon.textContent = app.icon; } // manifest emoji — package branding
    else { icon.style.color = '#fff'; icon.innerHTML = uiIcon(app.icon || 'package', 28); }

    const label = document.createElement('span');
    label.className = 'drawer-item-label';
    label.textContent = app.title;

    item.appendChild(icon);
    item.appendChild(label);

    // #725: favorite star badge (SVG glyph — no decorative emoji, #234) +
    // reorder handle (CSS dot grip, visible apps only)
    if (isFav) {
        const star = document.createElement('span');
        star.className = 'drawer-fav-star';
        star.innerHTML = uiIcon('star', ICON_SIZES.sm);
        star.title = t('drawer.favorite');
        item.appendChild(star);
    }
    if (!isHiddenApp) {
        const handle = document.createElement('span');
        handle.className = 'drawer-reorder-handle';
        handle.setAttribute('data-testid', `drawer-reorder-handle-${app.id}`);
        handle.title = t('drawer.reorder_handle');
        handle.addEventListener('mousedown', function(e) {
            e.stopPropagation();
            item.dataset.reorder = '1';
            _reorderSourceId = app.id;
            if (_drawerEl) _drawerEl.classList.add('reorder-drag');
            // A mousedown without a drag must not leave the item armed.
            const clear = () => {
                delete item.dataset.reorder;
                if (_reorderSourceId === app.id) _reorderSourceId = '';
                if (_drawerEl && !_drawerEl.classList.contains('drag-fade')) {
                    _drawerEl.classList.remove('reorder-drag');
                }
                document.removeEventListener('mouseup', clear);
            };
            document.addEventListener('mouseup', clear);
        });
        item.appendChild(handle);
    }
    return item;
}

// ── Right-click menu on drawer items ─────────────────────────────────────

function _showItemCtx(x, y, app, isHiddenApp) {
    if (_ctxMenu) { _ctxMenu.remove(); _ctxMenu = null; }
    const ctx = document.createElement('div');
    ctx.className = 'drawer-ctx-menu';
    ctx.setAttribute('data-testid', 'drawer-ctx-menu');
    const pinned = getVisibleApps().includes(app.id);
    const fav = getFavorites().includes(app.id);

    const actions = [
        { label: t('drawer.ctx.open'), icon: 'play', testid: 'drawer-ctx-open', run() { closeDrawer(); if (window.openApp) window.openApp(app.id); } },
        pinned
            ? { label: t('drawer.ctx.unpin'), icon: 'monitor', testid: 'drawer-ctx-unpin', run() { removeFromDesktop(app.id); _renderContent(_searchInput ? _searchInput.value : ''); refreshDesktopIcons(); } }
            : { label: t('drawer.ctx.pin'), icon: 'pin', testid: 'drawer-ctx-pin', run() { addToDesktop(app.id); _renderContent(_searchInput ? _searchInput.value : ''); refreshDesktopIcons(); } },
        // #725: favorites + hide/restore
        fav
            ? { label: t('drawer.ctx.unfav'), icon: 'star', testid: 'drawer-ctx-unfav', run() { toggleFavorite(app.id); _renderContent(_searchInput ? _searchInput.value : ''); } }
            : { label: t('drawer.ctx.fav'), icon: 'star', testid: 'drawer-ctx-fav', run() { toggleFavorite(app.id); _renderContent(_searchInput ? _searchInput.value : ''); } },
        isHiddenApp
            ? { label: t('drawer.ctx.restore'), icon: 'undo', testid: 'drawer-ctx-restore', run() { unhideApp(app.id); _renderContent(_searchInput ? _searchInput.value : ''); } }
            : { label: t('drawer.ctx.hide'), testid: 'drawer-ctx-hide', run() { hideApp(app.id); _renderContent(_searchInput ? _searchInput.value : ''); } },
    ];

    actions.forEach((a, i) => {
        const el = document.createElement('div');
        el.className = 'drawer-ctx-item';
        Object.assign(el.style, { display: 'flex', alignItems: 'center', gap: '8px' });
        el.setAttribute('data-testid', `drawer-ctx-${app.id}-${a.testid.split('-').pop()}`);
        if (a.icon) {
            const ic = document.createElement('span');
            ic.style.display = 'inline-flex';
            ic.innerHTML = uiIcon(a.icon, ICON_SIZES.lg);
            el.appendChild(ic);
        }
        el.appendChild(document.createTextNode(a.label));
        el.addEventListener('click', (ev) => { ev.stopPropagation(); _closeItemCtx(); a.run(); });
        ctx.appendChild(el);
    });

    ctx.style.left = Math.min(x, window.innerWidth - 200) + 'px';
    ctx.style.top = Math.min(y, window.innerHeight - actions.length * 34 - 8) + 'px';
    document.body.appendChild(ctx);
    _ctxMenu = ctx;
    setTimeout(() => {
        document.addEventListener('mousedown', _ctxOutsideClose, true);
        document.addEventListener('contextmenu', _ctxOutsideClose, true);
    }, 10);
}

function _ctxOutsideClose(e) {
    if (_ctxMenu && !_ctxMenu.contains(e.target)) _closeItemCtx();
}

function _closeItemCtx() {
    if (_ctxMenu) { _ctxMenu.remove(); _ctxMenu = null; }
    document.removeEventListener('mousedown', _ctxOutsideClose, true);
    document.removeEventListener('contextmenu', _ctxOutsideClose, true);
}

// Public render API for tests/other modules
export function renderAppDrawer() {
    if (_drawerOpen) _renderContent(_searchInput ? _searchInput.value : '');
}

// #215: the old `window._drawerOpen/_openDrawer/_closeDrawer/_toggleDrawer`
// compatibility hooks are gone — the functions above are ES exports, the
// topbar button is bound in initAppDrawer(), and core/registry.js closes the
// drawer after a desktop pin-drop via the `ethos-close-app-drawer` event
// (bound below). Registry must not import apps/: app-drawer already imports
// core/registry.js, so a reverse import would be circular.
