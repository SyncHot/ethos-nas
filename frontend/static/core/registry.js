// EthOS NAS — Application Registry + Desktop Icons rendering (T-MW: right-click context menu)

import { getVisibleApps, addToDesktop, removeFromDesktop, resetToDefault, getPositions, setPosition, clearPositions } from './desktop-layout.js';
import { openWindows as _openWins, focusWindow as _focusWin, restoreWindowWin as _restoreWin, isMultiWindowApp } from './window-manager.js';
import { getAppIcon, APP_ICON_GRADIENTS, FALLBACK_GRADIENT } from './app-icons.js';
import { FEATURE_ICON_SIZES, ICON_SIZES, uiIcon } from './icons.js';
import { escapeAttr, escapeHtml } from './utils.js';
import { t, localizePackageField } from './i18n.js';

export function appTitle(appId) {
    const app = APP_REGISTRY[appId];
    return app ? t(app.titleKey) : appId;
}
import { delegate } from './delegate.js';
import { isAdmin } from './api.js';
import { openTrashFromDesktop, emptyTrashFromDesktop, refreshTrashBadge } from './desktop-trash.js';

// `icon` holds a core/icons.js glyph name — the fallback when an app has no
// branded tile in app-icons.js (#229: decorative emoji are gone from shell
// chrome; every glyph lives in one icon module).
const APP_REGISTRY = {
    overview:    { id: 'overview', titleKey: 'app.overview.title', icon: 'chart' },
    storage:     { id: 'storage', titleKey: 'app.storage.title', icon: 'disk' },
    files:       { id: 'files', titleKey: 'app.files.title', icon: 'folder' },
    trash:       { id: 'trash', titleKey: 'app.trash.title', icon: 'trash' },
    terminal:    { id: 'terminal', titleKey: 'app.terminal.title', icon: 'terminal' },
    network:     { id: 'network', titleKey: 'app.network.title', icon: 'network' },
    security:    { id: 'security', titleKey: 'app.security.title', icon: 'shield' },
    services:    { id: 'services', titleKey: 'app.services.title', icon: 'settings' },
    settings:    { id: 'settings', titleKey: 'app.settings.title', icon: 'wrench' },
    processes:   { id: 'processes', titleKey: 'app.processes.title', icon: 'list' },
    logs:        { id: 'logs', titleKey: 'app.logs.title', icon: 'fileText' },
    audit:       { id: 'audit', titleKey: 'app.audit.title', icon: 'receipt' },
    packages:    { id: 'packages', titleKey: 'app.packages.title', icon: 'package' },
    smart:       { id: 'smart',     titleKey: 'app.smart.title', icon: 'activity' },
    cron:        { id: 'cron',      titleKey: 'app.cron.title', icon: 'clock' },
    search:      { id: 'search',   titleKey: 'app.search.title', icon: 'search' },
    'shared-links': { id: 'shared-links', titleKey: 'app.shared-links.title', icon: 'link' },
    sharing:     { id: 'sharing',  titleKey: 'app.sharing.title', icon: 'share' },
    podcast:     { id: 'podcast', titleKey: 'app.podcast.title', icon: 'mic' },
    cloud_sync:  { id: 'cloud_sync', titleKey: 'app.cloud_sync.title', icon: 'cloud' },
    fim:         { id: 'fim', titleKey: 'app.fim.title', icon: 'shield' },
};

export function getRegistry() {
    const out = {};
    for (const [id, app] of Object.entries(APP_REGISTRY)) {
        if (isAppVisible(id)) out[id] = { ...app, title: t(app.titleKey) };
    }
    return out;
}

// UI-only visibility: these apps are useless to non-admins (every endpoint is
// admin-only — the Terminal WS rejects non-admin targets with close 4003,
// /api/terminal/options answers 403, GET /api/processes would leak every
// user's cmdline and the whole Cron router requires admin). The backend still
// enforces it; this just avoids a dead window.
const APP_MIN_ROLE = { security: 'admin', terminal: 'admin', processes: 'admin', cron: 'admin', audit: 'admin', services: 'admin' };

export function isAppVisible(appId) {
    return APP_MIN_ROLE[appId] !== 'admin' || isAdmin();
}

function _buildIconHtml(app) {
    const title = t(app.titleKey);
    const ic = getAppIcon(app.id, 30);
    const bg = APP_ICON_GRADIENTS[app.id] || FALLBACK_GRADIENT;
    const inner = ic ? ic.svg : uiIcon(app.icon, FEATURE_ICON_SIZES.tileLg);
    // Trash shows a live item count; the badge is (re)filled after every render.
    const badge = app.id === 'trash'
        ? `<span class="desktop-trash-badge" id="desktopTrashBadge" data-testid="desktop-trash-badge" aria-label="${escapeAttr(t('shell.desktop.trash_badge_aria'))}" hidden></span>`
        : '';
    // #213: data-action + delegated listeners (initDesktopCtxMenu) replace the
    // inline onclick/oncontextmenu string handlers. #215: the inline ondragstart
    // is gone too — initDesktopReorder binds a delegated dragstart listener.
    // #467: role=button + tabindex make the icon keyboard-reachable; the
    // delegated keydown in initDesktopCtxMenu opens it on Enter/Space.
    return `<div class="desktop-icon" data-testid="desktop-icon-${app.id}" draggable="true"
                    role="button" tabindex="0" aria-label="${escapeAttr(title)}"
                    data-action="desktop-icon" data-app-id="${escapeAttr(app.id)}">
        <div class="icon-img" style="background:${bg};color:#fff">${inner}${badge}</div>
        <span class="icon-label">${escapeHtml(title)}</span>
    </div>`;
}

// ── T-MW: Right-click context menu on desktop icons (event delegation) ─────

let _desktopCtxMenu = null;

// Desktop menus open at the pointer, but the Trash shortcut sits in the
// bottom-right corner by default — unclamped it ran off the screen. Measure the
// finished menu, flip it to the other side of the pointer when needed, then
// clamp it into the viewport with a small margin.
function _placeDesktopCtx(ctx, x, y) {
    const margin = 8;
    const width = ctx.offsetWidth;
    const height = ctx.offsetHeight;
    let left = x;
    let top = y;
    if (left + width > window.innerWidth - margin) left = x - width;
    if (top + height > window.innerHeight - margin) top = y - height;
    ctx.style.left = `${Math.max(margin, Math.min(left, window.innerWidth - width - margin))}px`;
    ctx.style.top = `${Math.max(margin, Math.min(top, window.innerHeight - height - margin))}px`;
}

export function _showDesktopCtx(e, appId) {
    if (!e || !(e instanceof Event)) return;
    e.preventDefault(); e.stopPropagation();
    if (_desktopCtxMenu) { _desktopCtxMenu.remove(); _desktopCtxMenu = null; }

    const cx = e.clientX ?? 50, cy = e.clientY ?? 50;
    const ctx = document.createElement('div');
    Object.assign(ctx.style, {
        position: 'fixed', left: cx + 'px', top: cy + 'px', zIndex: 9001,
        background: 'var(--surface-1)', border: '1px solid var(--border)',
        borderRadius: '10px', padding: '4px 0',
        minWidth: 'min(180px, calc(100vw - 16px))',
        maxWidth: 'calc(100vw - 16px)', maxHeight: 'calc(100vh - 16px)', overflowY: 'auto',
        boxShadow: '0 16px 48px rgba(0,0,0,0.5)',
        fontFamily: "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif",
    });
    ctx.setAttribute('data-testid', 'icon-ctx-' + appId);

    const existingCount = _countWindowsByApp(appId);

    const isVisible = getVisibleApps().includes(appId);

    // Trash is a shortcut into Files, not a window app of its own, so it
    // gets its own menu instead of the generic Open / New Window entries.
    const items = appId === 'trash'
        ? [
            { label: t('shell.desktop.trash_open'), icon: 'trash', dataTestId: 'icon-ctx-trash-open', action() { openTrashFromDesktop(); _closeDesktopCtx(); } },
            { label: t('shell.desktop.trash_empty'), icon: 'trash', dataTestId: 'icon-ctx-trash-empty', action() { emptyTrashFromDesktop(); _closeDesktopCtx(); } },
            { label: t('shell.desktop.trash_refresh'), icon: 'refresh', dataTestId: 'icon-ctx-trash-refresh', action() { refreshTrashBadge(); _closeDesktopCtx(); } },
        ]
        : [
            { label: existingCount > 0 ? t('shell.desktop.open_focus') : t('shell.desktop.open'), icon: existingCount > 0 ? 'monitor' : 'play', dataTestId: 'icon-ctx-' + appId + '-open', action() { if (existingCount > 0) { _focusExistingWindow(appId); } else { openApp(appId); } _closeDesktopCtx(); } },
        ];

    // Only multi-window apps (Files) offer "New Window" — single-instance
    // apps focus their existing window instead.
    if (isMultiWindowApp(appId)) {
        items.push({ label: t('shell.desktop.new_window'), icon: 'window', dataTestId: 'icon-ctx-' + appId + '-new-window', action() { openApp(appId); _closeDesktopCtx(); } });
    }

    // Hide / Show on Desktop toggle
    if (isVisible) {
        items.push({ label: t('shell.desktop.remove'), icon: 'monitor', dataTestId: 'icon-ctx-' + appId + '-hide', action() { _removeIcon(appId); _closeDesktopCtx(); } });
    } else {
        // App is unpinned — pin it to the desktop
        items.push({ label: t('shell.desktop.pin'), icon: 'pin', dataTestId: 'icon-ctx-' + appId + '-show', action() {
            addToDesktop(appId);
            refreshDesktopIcons(); _closeDesktopCtx();
        }});
    }

    // Reset desktop (unpin everything)
    items.push({ label: t('shell.desktop.reset'), icon: 'undo', dataTestId: 'icon-ctx-' + appId + '-reset', action() { resetToDefault(); refreshDesktopIcons(); _closeDesktopCtx(); } });

    items.forEach(it => {
        const el = document.createElement('div');
        Object.assign(el.style, { padding: '8px 16px', fontSize: '13px', color: 'var(--text-1)', cursor: 'pointer', transition: 'background 0.1s', display: 'flex', alignItems: 'center', gap: '8px' });
        if (it.icon) {
            const ic = document.createElement('span');
            ic.style.display = 'inline-flex';
            ic.innerHTML = uiIcon(it.icon, ICON_SIZES.lg);
            el.appendChild(ic);
        }
        el.appendChild(document.createTextNode(it.label));
        if (it.dataTestId) el.setAttribute('data-testid', it.dataTestId);
        el.onmouseenter = () => { el.style.background = 'rgba(91,154,255,0.15)'; };
        el.onmouseleave = () => { el.style.background = 'transparent'; };
        el.onclick = (ev2) => { ev2.stopPropagation(); it.action(); };
        ctx.appendChild(el);
    });

    document.body.appendChild(ctx);
    _placeDesktopCtx(ctx, cx, cy);
    _desktopCtxMenu = ctx;

    const closeCtx = (ev3) => { if (_desktopCtxMenu && !_desktopCtxMenu.contains(ev3.target)) { _closeDesktopCtx(); } };
    setTimeout(() => { document.addEventListener('mousedown', closeCtx, true); document.addEventListener('contextmenu', () => { _closeDesktopCtx(); }); }, 10);
}

export function _closeDesktopCtx() {
    if (_desktopCtxMenu) { _desktopCtxMenu.remove(); _desktopCtxMenu = null; }
}

function _countWindowsByApp(appId) {
    let n = 0; for (const [k, v] of _openWins.entries()) { if (v.appId === appId) n++; } return n;
}

function _focusExistingWindow(appId) {
    for (const [k, v] of _openWins.entries()) {
        if (v.appId === appId && v.element) {
            if (v.element.classList.contains('minimized')) _restoreWin(v.element);
            else _focusWin(v.element);
            return;
        }
    }
}

// Event delegation (#213): one click listener (via core/delegate.js) plus one
// contextmenu listener on the #desktopIcons container replace the inline
// onclick/oncontextmenu string handlers the icon templates used to carry.
// Icons declare data-action="desktop-icon" + data-app-id (built-in ids and
// pkg-* alike); a right-click that hits no icon is the desktop background menu.
export function initDesktopCtxMenu() {
    const container = document.getElementById('desktopIcons');
    if (!container || container._ctxAttached) return;
    delegate(container, 'click', '[data-action="desktop-icon"]', {
        'desktop-icon': (_e, el) => { openApp(el.dataset.appId); },
    });
    // #467: keyboard access — Enter/Space opens the focused icon (role=button).
    // preventDefault stops Space from scrolling the desktop canvas.
    delegate(container, 'keydown', '[data-action="desktop-icon"]', {
        'desktop-icon': (e, el) => {
            if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
                e.preventDefault();
                openApp(el.dataset.appId);
            }
        },
    });
    container.addEventListener('contextmenu', (e) => {
        const iconEl = e.target.closest('[data-action="desktop-icon"]');
        if (!iconEl) { _showDesktopBackgroundCtx(e); return; } // empty desktop
        _showDesktopCtx(e, iconEl.dataset.appId);
    });
    container._ctxAttached = true;
}

/** Right-click on empty desktop space — desktop-wide commands. */
function _showDesktopBackgroundCtx(e) {
    if (!e || !(e instanceof Event)) return;
    e.preventDefault(); e.stopPropagation();
    if (_desktopCtxMenu) { _desktopCtxMenu.remove(); _desktopCtxMenu = null; }

    const ctx = document.createElement('div');
    Object.assign(ctx.style, {
        position: 'fixed', left: (e.clientX ?? 50) + 'px', top: (e.clientY ?? 50) + 'px',
        zIndex: 9001, background: 'var(--surface-1)', border: '1px solid var(--border)',
        borderRadius: '10px', padding: '4px 0',
        minWidth: 'min(200px, calc(100vw - 16px))',
        maxWidth: 'calc(100vw - 16px)', maxHeight: 'calc(100vh - 16px)', overflowY: 'auto',
        boxShadow: '0 16px 48px rgba(0,0,0,0.5)',
        fontFamily: "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif",
    });
    ctx.setAttribute('data-testid', 'desktop-ctx');

    const items = [
        { label: 'Auto-arrange icons', icon: 'grid', testid: 'desktop-ctx-auto-arrange', action() { autoArrangeDesktopIcons(); _closeDesktopCtx(); } },
    ];
    for (const it of items) {
        const el = document.createElement('div');
        Object.assign(el.style, { padding: '8px 16px', fontSize: '13px', color: 'var(--text-1)', cursor: 'pointer', transition: 'background 0.1s', display: 'flex', alignItems: 'center', gap: '8px' });
        if (it.icon) {
            const ic = document.createElement('span');
            ic.style.display = 'inline-flex';
            ic.innerHTML = uiIcon(it.icon, ICON_SIZES.lg);
            el.appendChild(ic);
        }
        el.appendChild(document.createTextNode(it.label));
        if (it.testid) el.setAttribute('data-testid', it.testid);
        el.onmouseenter = () => { el.style.background = 'rgba(91,154,255,0.15)'; };
        el.onmouseleave = () => { el.style.background = 'transparent'; };
        el.onclick = (ev2) => { ev2.stopPropagation(); it.action(); };
        ctx.appendChild(el);
    }

    document.body.appendChild(ctx);
    _placeDesktopCtx(ctx, e.clientX ?? 50, e.clientY ?? 50);
    _desktopCtxMenu = ctx;
    const closeCtx = (ev3) => { if (_desktopCtxMenu && !_desktopCtxMenu.contains(ev3.target)) _closeDesktopCtx(); };
    setTimeout(() => { document.addEventListener('mousedown', closeCtx, true); document.addEventListener('contextmenu', () => { _closeDesktopCtx(); }); }, 10);
}

// ── Dynamic package icons (pkg-*) — cached so the single-pass renderer can draw them ──
let _pkgIconData = []; // [{id, name, icon}] from /api/packages/desktop-icons

export function setPkgIconData(icons) {
    _pkgIconData = Array.isArray(icons) ? icons : [];
    renderDesktopIcons();
}

// #35 — synchronous "is this Packages package installed?" check for callers
// that must not re-fetch the catalogue (Files falls back to its built-in
// preview when the Photos package is absent). The desktop-icons cache is the
// source of truth: it lists installed packages that ship a UI.
export function isPackageInstalled(pkgId) {
    return _pkgIconData.some(p => p && p.id === pkgId);
}

function _buildPkgIconHtml(pkg) {
    // A package's own manifest icon (≤2 chars) is package branding and stays;
    // the generic fallback is a core/icons.js glyph, not an emoji (#229).
    const icon = typeof pkg.icon === 'string' && pkg.icon.length <= 2 ? pkg.icon : '';
    const inner = pkg.icon_url
        ? `<img src="${escapeAttr(pkg.icon_url)}" alt="" style="width:100%;height:100%;object-fit:cover;border-radius:inherit;">`
        : (icon ? escapeHtml(icon) : uiIcon('package', FEATURE_ICON_SIZES.tile));
    const bg = pkg.icon_url ? 'background:#0ea5e9' : 'background:linear-gradient(135deg,#0ea5e9,#0284c7)';
    const label = localizePackageField(pkg, 'name') || pkg.id;
    // #213: data-action + delegated listeners replace the inline string
    // handlers (see _buildIconHtml). #215: dragstart is delegated too.
    // #467: role=button + tabindex — keyboard-accessible like core icons.
    return `<div class="desktop-icon" data-testid="desktop-icon-${escapeAttr(pkg.id)}" draggable="true"
                role="button" tabindex="0" aria-label="${escapeAttr(label)}"
                data-action="desktop-icon" data-app-id="pkg-${escapeAttr(pkg.id)}">
        <div class="icon-img" style="${bg}">${inner}</div>
        <span class="icon-label">${escapeHtml(label)}</span></div>`;
}

// ── Free desktop placement ───────────────────────────────────────────
// Icons live on a fixed grid (like Windows/macOS) instead of a flow layout, so
// the user can drop one anywhere on the desktop. Cells — not pixels — are what
// gets stored, so a different window size does not scatter everything.
const CELL_W = 96, CELL_H = 100, CELL_GAP = 8;
const STEP_X = CELL_W + CELL_GAP;
const STEP_Y = CELL_H + CELL_GAP;
const PAD_LEFT = 24, PAD_RIGHT = 24, PAD_BOTTOM = 96, PAD_TOP_EXTRA = 16;

function _gridGeometry() {
    const el = document.getElementById('desktopIcons');
    const cs = getComputedStyle(document.documentElement);
    const barH = parseFloat(cs.getPropertyValue('--topbar-h')) || 42;
    // A package ribbon on the right edge reserves a gutter so the rightmost
    // icon column moves inward instead of being covered.
    const gutter = Math.max(0, parseFloat(cs.getPropertyValue('--desktop-right-gutter')) || 0);
    // While the desktop is hidden (login overlay) clientWidth is 0 — fall back
    // to the viewport so the very first render still gets a sane grid.
    const vw = (el && el.clientWidth) || window.innerWidth;
    const vh = (el && el.clientHeight) || window.innerHeight;
    const leftPad = PAD_LEFT, topPad = barH + PAD_TOP_EXTRA;
    const rightPad = PAD_RIGHT + gutter;
    const cols = Math.max(1, Math.floor((vw - leftPad - rightPad + CELL_GAP) / STEP_X));
    const rows = Math.max(1, Math.floor((vh - topPad - PAD_BOTTOM + CELL_GAP) / STEP_Y));
    return { leftPad, topPad, rightPad, cols, rows };
}

/** Resolve a rendered icon's data-testid to its layout id. */
function _iconId(el) {
    const raw = (el.getAttribute('data-testid') || '').replace(/^desktop-icon-/, '');
    return APP_REGISTRY[raw] ? raw : 'pkg-' + raw;
}

/**
 * Decide a cell for every pinned icon.
 * Stored cells win when they still fit the grid; the rest fill the remaining
 * cells column-major (top→bottom, then next column), like a real desktop.
 */
function _computePlacement(ids) {
    const geom = _gridGeometry();
    const stored = getPositions();
    const key = (c, r) => c + ':' + r;
    const used = new Set();
    const map = new Map();

    for (const id of ids) {
        const p = stored[id];
        if (!p || typeof p.c !== 'number' || typeof p.r !== 'number') continue;
        const c = Math.max(0, Math.min(geom.cols - 1, p.c));
        const r = Math.max(0, Math.min(geom.rows - 1, p.r));
        if (used.has(key(c, r))) continue;
        used.add(key(c, r));
        map.set(id, { c, r });
    }
    // The Trash shortcut belongs in the bottom-right corner until the user drags
    // it elsewhere: claim the free cell closest to that corner before the
    // column-major auto-fill (so "Auto-arrange" also restores it there).
    for (const id of ids) {
        if (id !== 'trash' || map.has(id)) continue;
        let spot = null;
        for (let c = geom.cols - 1; c >= 0 && !spot; c--) {
            for (let r = geom.rows - 1; r >= 0 && !spot; r--) {
                if (!used.has(key(c, r))) spot = { c, r };
            }
        }
        if (!spot) continue;
        used.add(key(spot.c, spot.r));
        map.set(id, spot);
    }
    for (const id of ids) {
        if (map.has(id)) continue;
        let spot = null;
        for (let c = 0; c < geom.cols && !spot; c++) {
            for (let r = 0; r < geom.rows && !spot; r++) {
                if (!used.has(key(c, r))) spot = { c, r };
            }
        }
        if (!spot) spot = { c: 0, r: 0 }; // grid smaller than the icon count
        used.add(key(spot.c, spot.r));
        map.set(id, spot);
    }
    return { map, geom };
}

export function renderDesktopIcons() {
    const container = document.getElementById('desktopIcons');
    if (!container) return;

    // Single pass in PIN order — the visible list is authoritative for desktop
    // layout. Rendering from it (not the drawer order) guarantees a pinned app
    // always shows, even if the saved layout predates that app.
    // Unknown ids (a saved layout from an app we merged away, e.g. systemd)
    // must not reserve a grid cell — the backend migrates them, this is the
    // first-paint safety net for the local cache.
    const visibleApps = getVisibleApps()
        .filter(isAppVisible)
        .filter((id) => {
            if (id.startsWith('pkg-')) return isPackageInstalled(id.slice(4));
            return Boolean(APP_REGISTRY[id]);
        });
    const pkgsById = new Map(_pkgIconData.map(p => [p.id, p]));

    let html = '';
    for (const id of visibleApps) {
        if (id.startsWith('pkg-')) {
            const pkg = pkgsById.get(id.slice(4));
            if (pkg) html += _buildPkgIconHtml(pkg); // unloaded package — appears once data loads
            continue;
        }
        const app = APP_REGISTRY[id];
        if (app) html += _buildIconHtml(app);
    }
    container.innerHTML = html;

    // Free placement: pin each element to its grid cell.
    const { map, geom } = _computePlacement(visibleApps);
    for (const el of container.querySelectorAll('.desktop-icon')) {
        const cell = map.get(_iconId(el));
        if (!cell) continue;
        el.style.left = `${geom.leftPad + cell.c * STEP_X}px`;
        el.style.top = `${geom.topPad + cell.r * STEP_Y}px`;
    }

    // The badge element is recreated by innerHTML above — refill it from the
    // cached/API count so it never flickers away after a re-render.
    refreshTrashBadge();
}

// Re-render desktop icons (built-in + dynamic pkg-* in one pass).
export function refreshDesktopIcons() {
    renderDesktopIcons();
}

// ── Desktop icon removal ──────────────────────────────────────────────
function _removeIcon(appId) {
    removeFromDesktop(appId);
    refreshDesktopIcons();
}

// ── Drag-and-drop reordering of desktop icons ───────────────────────────
const ICON_DRAG_TYPE = 'application/x-ethos-desktop-icon';

// #215: delegated dragstart (bound once in initDesktopReorder) replaces the
// inline `ondragstart="window._onIconDragStart(...)"` template handlers — the
// app id comes from the icon's data-app-id.
function _onIconDragStart(event) {
    const el = event.target && event.target.closest ? event.target.closest('.desktop-icon') : null;
    if (!el || !el.dataset || !el.dataset.appId) return;
    // Marker type so the drawer-drop hint doesn't fire for own-icon drags
    event.dataTransfer.setData(ICON_DRAG_TYPE, el.dataset.appId);
    event.dataTransfer.effectAllowed = 'move';
    if (el.classList) setTimeout(() => el.classList.add('dragging'), 0); // after drag-image capture
}

function _setDropTarget(container, el) {
    const cur = container.querySelector('.desktop-icon.drop-target');
    if (cur && cur !== el) cur.classList.remove('drop-target');
    if (el) el.classList.add('drop-target');
}

function _clearDropTarget() {
    document.querySelectorAll('#desktopIcons .desktop-icon.drop-target')
        .forEach(el => el.classList.remove('drop-target'));
}

function _cellAtPoint(container, geom, event) {
    const rect = container.getBoundingClientRect();
    const col = Math.round((event.clientX - rect.left - geom.leftPad) / STEP_X);
    const row = Math.round((event.clientY - rect.top - geom.topPad) / STEP_Y);
    return {
        c: Math.max(0, Math.min(geom.cols - 1, col)),
        r: Math.max(0, Math.min(geom.rows - 1, row)),
    };
}

function _nearestFreeCell(map, geom, target, movingId = null) {
    const taken = new Set();
    for (const [id, cell] of map) {
        if (id !== movingId) taken.add(cell.c + ':' + cell.r);
    }
    const key = (cell) => cell.c + ':' + cell.r;
    if (!taken.has(key(target))) return target;

    let best = null, bestDist = Infinity;
    for (let c = 0; c < geom.cols; c++) {
        for (let r = 0; r < geom.rows; r++) {
            if (taken.has(c + ':' + r)) continue;
            const distance = (c - target.c) ** 2 + (r - target.r) ** 2;
            if (distance < bestDist) {
                bestDist = distance;
                best = { c, r };
            }
        }
    }
    return best || target;
}

/**
 * Drop handler: put the dragged icon in the grid cell under the pointer and
 * persist it. Dropping onto an occupied cell moves the icon to the nearest free
 * one instead of silently doing nothing.
 */
function _placeIconOnDrop(container, appId, e) {
    const visible = getVisibleApps()
        .filter(isAppVisible)
        .filter((id) => {
            if (id.startsWith('pkg-')) return isPackageInstalled(id.slice(4));
            return Boolean(APP_REGISTRY[id]);
        });
    const { map, geom } = _computePlacement(visible);
    const target = _cellAtPoint(container, geom, e);
    const cell = _nearestFreeCell(map, geom, target, appId);
    setPosition(appId, cell.c, cell.r);
    refreshDesktopIcons();
}

/** Put every icon back on the automatic grid (drops manual placement). */
export function autoArrangeDesktopIcons() {
    clearPositions();
    refreshDesktopIcons();
}

export function initDesktopReorder() {
    const container = document.getElementById('desktopIcons');
    if (!container || container._reorderAttached) return;
    container._reorderAttached = true;

    // #215: delegated dragstart for icon reordering (was window._onIconDragStart).
    container.addEventListener('dragstart', _onIconDragStart);

    container.addEventListener('dragover', (e) => {
        if (!e.dataTransfer || !Array.from(e.dataTransfer.types).includes(ICON_DRAG_TYPE)) return;
        e.preventDefault(); // allow drop on the grid
        e.dataTransfer.dropEffect = 'move';
        _setDropTarget(container, e.target.closest ? e.target.closest('.desktop-icon') : null);
    });

    container.addEventListener('dragleave', (e) => {
        if (!container.contains(e.relatedTarget)) _clearDropTarget();
    });

    container.addEventListener('drop', (e) => {
        const appId = e.dataTransfer && e.dataTransfer.getData(ICON_DRAG_TYPE);
        if (!appId) return; // not an icon drag — let the drawer-drop zone handle it
        e.preventDefault();
        e.stopPropagation();
        _clearDropTarget();
        container.querySelectorAll('.desktop-icon.dragging').forEach(el => el.classList.remove('dragging'));
        _placeIconOnDrop(container, appId, e);
    });

    // dragend fires on the source icon even when the drop is cancelled/invalid.
    container.addEventListener('dragend', () => {
        _clearDropTarget();
        container.querySelectorAll('.desktop-icon.dragging').forEach(el => el.classList.remove('dragging'));
    });
}

// ── Desktop drop zone — drag an app from the App Drawer onto the desktop to pin it ──
// Attached to document.body because the desktop icon grid is fit-content and can
// be empty (zero size) — the drop target must be the whole desktop area.
let _dropGhost = null;

function _isOverDesktop(e) {
    const t = e.target;
    if (t.closest && (t.closest('.app-window') || t.closest('.taskbar') || t.closest('.topbar') || t.closest('.app-drawer-panel') || t.closest('#appDrawerPanel'))) return false;
    return true;
}

export function initDesktopDropZone() {
    if (document.body._dropBound) return;
    document.body.addEventListener('dragover', function(e) {
        if (!e.dataTransfer || !e.dataTransfer.types) return;
        const types = Array.from(e.dataTransfer.types);
        if (types.includes(ICON_DRAG_TYPE)) return; // reordering own desktop icon — not a drawer drag
        // Files item drags (dropped on the Trash icon) are not app pins.
        if (types.includes('application/x-ethos-fm-items')) return;
        if (!types.includes('text/plain')) return;
        if (!_isOverDesktop(e)) { if (_dropGhost) _dropGhost.classList.remove('active'); return; }
        e.preventDefault();
        e.dataTransfer.dropEffect = 'copy';
        if (!_dropGhost) {
            _dropGhost = document.createElement('div');
            _dropGhost.id = 'desktopDropHint';
            document.body.appendChild(_dropGhost);
        }
        _dropGhost.classList.add('active');
    });
    document.body.addEventListener('dragleave', function(e) {
        if (e.relatedTarget) return; // moving within the document, not leaving
        if (_dropGhost) _dropGhost.classList.remove('active');
    });
    document.body.addEventListener('drop', function(e) {
        if (_dropGhost) _dropGhost.classList.remove('active');
        if (!_isOverDesktop(e)) return;
        const types = e.dataTransfer && e.dataTransfer.types ? Array.from(e.dataTransfer.types) : [];
        // Files drags set text/plain to file names — never treat those as
        // app ids (the Trash icon has its own drop handler).
        if (types.includes('application/x-ethos-fm-items')) return;
        const appId = e.dataTransfer.getData('text/plain');
        if (!appId || !/^[a-z0-9-]+$/i.test(appId)) return;
        e.preventDefault();
        const visible = getVisibleApps();
        if (visible.includes(appId)) return;
        const container = document.getElementById('desktopIcons');
        const { map, geom } = _computePlacement(visible);
        const target = container ? _cellAtPoint(container, geom, e) : { c: 0, r: 0 };
        const cell = _nearestFreeCell(map, geom, target);
        // Insert after the icon whose center is closest to the left of the drop point
        let pos = -1;
        if (container) {
            const icons = Array.from(container.querySelectorAll('.desktop-icon'));
            let anchorId = null;
            let bestDx = -Infinity;
            for (const el of icons) {
                const r = el.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                if (cx <= e.clientX && cx > bestDx) { bestDx = cx; anchorId = el.getAttribute('data-testid'); }
            }
            if (anchorId) {
                const rawId = anchorId.replace(/^desktop-icon-/, '');
                const visible = getVisibleApps();
                // testid is the raw id for built-ins; package icons are stored as "pkg-{id}"
                const ai = visible.includes(rawId) ? visible.indexOf(rawId) : visible.indexOf('pkg-' + rawId);
                if (ai >= 0) pos = ai + 1;
            }
        }
        addToDesktop(appId, pos);
        setPosition(appId, cell.c, cell.r);
        refreshDesktopIcons();
        // Pinned — close the drawer (Ubuntu behavior after dropping on the
        // desktop). #215: event instead of window._closeDrawer — registry must
        // not import apps/ (app-drawer imports registry; reverse would cycle).
        document.dispatchEvent(new CustomEvent('ethos-close-app-drawer'));
    });
    document.body._dropBound = true;
}
