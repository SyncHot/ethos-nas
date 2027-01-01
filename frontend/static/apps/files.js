// EthOS NAS — File Manager App (multi-window Nautilus-style with unified components)
import { escapeAttr } from '../core/utils.js';
import { openWindows } from '../core/window-manager.js';
import { apiFetch, apiJsonFetch, readErrorDetail } from '../core/api.js';
import { getUploadStatus, showUploadPanel } from '../core/upload-engine.js';
import { addNotification, toggleNotificationDrawer } from '../core/notification-center.js';
import { logError, logWarn } from '../core/logger.js';
import { showAlert, showConfirm as showModalConfirm, showPrompt } from '../core/modal.js';
import { openShareDialog } from '../core/share-dialog.js';
import { consumeContext, setContext } from '../core/app-links.js';
import { isPackageInstalled } from '../core/registry.js';
import { delegate } from '../core/delegate.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
// fm-controls.js owns the hidden-files / view-mode toggles; it imports
// fmWindowStates from this module, so the cycle is safe (it only reads the
// state inside function bodies, never at module-evaluation time).
import { fmToggleHidden, fmSetViewMode } from './fm-controls.js';
// #238: the Trash view lives in ./files/trash.js. app.js and the desktop
// Trash bridge (#212/#214) still reach fmOpenTrash / fmEmptyTrash through
// this module, so they are re-exported here (the cycle is safe — see the
// note in files/trash.js).
import {
    fmOpenTrash, fmTrashToggleScope, fmEmptyTrash,
    fmTrashRestore, fmTrashPermanentDelete,
} from './files/trash.js';
export { fmOpenTrash, fmEmptyTrash };
// #237: the in-FM search lives in ./files/search.js (distinct from the desktop
// Search app in apps/search.js). The import cycle is safe — search.js only
// reads these inside function bodies (same pattern as files/trash.js).
import {
    fmSearch, fmSearchInput, fmSearchOpenResult, fmSearchOpenFile,
} from './files/search.js';
export { fmSearch, fmSearchInput, fmSearchOpenResult, fmSearchOpenFile };
// #235: the FM video player lives in ./files/video.js. app.js and
// files/contextmenu.js still reach the player through this module, so the
// public names are re-exported here (the cycle is safe — see the note in
// files/video.js).
import {
    _videoPlayer,
    fmOpenVideoPlayer, fmVideoPrev, fmVideoNext, fmVideoDelete,
    fmVideoCapture, fmCloseVideoPlayer,
} from './files/video.js';
export {
    fmOpenVideoPlayer, fmVideoPrev, fmVideoNext, fmVideoDelete,
    fmVideoCapture, fmCloseVideoPlayer,
};
// #241: the preview panel, properties dialog and shortcuts cheat sheet live
// in ./files/preview.js. app.js, the keyboard handler, files/search.js and
// files/contextmenu.js still reach them through this module, so they are
// re-exported here (the cycle is safe — see the note in files/preview.js).
import {
    _showProperties, fmShowPreview, fmToggleQuickLook, fmShowShortcuts,
} from './files/preview.js';
export { _showProperties, fmShowPreview, fmToggleQuickLook, fmShowShortcuts };
// #243: ZIP download + archive extraction live in ./files/archive.js.
// files/contextmenu.js still reaches them through this module, so the public
// names are re-exported here (the cycle is safe — see the note in
// files/archive.js).
import {
    _isArchivePath, _extractArchive, fmZipSelected,
    _selectedArchivePaths, _extractArchives, _extractToDialog,
} from './files/archive.js';
export { _isArchivePath, fmZipSelected, _selectedArchivePaths, _extractArchives, _extractToDialog };
// #242: drag & drop (OS upload + internal item DnD) and marquee selection live
// in ./files/dnd.js. files/contextmenu.js still reaches _fmItemElFromEvent
// through this module, so it is re-exported here (the cycle is safe — see the
// note in files/dnd.js).
import { _initFmDragDrop, _initFmItemDnd, _initFmMarquee, _fmItemElFromEvent } from './files/dnd.js';
export { _fmItemElFromEvent };
// #245: the favorites/shared sidebar rendering and the drawer/touch wiring live
// in ./files/sidebar.js. apps/search.js and files/contextmenu.js still reach
// fmOpenInNewWindow / fmToggleFavorite / _fmIsFavorite through this module, so
// they are re-exported here (the cycle is safe — see the note in
// files/sidebar.js).
import {
    _fmIsFavorite, fmLoadFavorites, fmLoadShared, toggleSidebar,
    fmToggleCurrentFolderFavorite, fmOpenInNewWindow, fmToggleFavorite,
    _fmWireTouch, fmSetPendingPath, fmConsumePendingPath,
} from './files/sidebar.js';
export { _fmIsFavorite, fmOpenInNewWindow, fmToggleFavorite };
// #247: the shared clipboard (copy/cut/paste/undo), the background-op tracker
// and the rename/download helpers live in ./files/ops.js. The keyboard
// handler, _fmWireActions/_fmSyncActionButtons and files/contextmenu.js,
// files/trash.js, files/video.js and files/preview.js still reach them through
// this module, so they are re-exported here (the cycle is safe — see the note
// in files/ops.js).
import {
    _fmClipboard, _fmClipboardEmpty, fmCopySelected, fmCutSelected, fmPaste,
    fmUndoLastOp, _trackFileOp, _fmReportOpResult, fmRenameSelected,
    _renameItem, _downloadFile, _copyPathToClipboard,
} from './files/ops.js';
export {
    _fmClipboard, _fmClipboardEmpty, fmCopySelected, fmCutSelected, fmPaste,
    fmUndoLastOp, _trackFileOp, _fmReportOpResult, fmRenameSelected,
    _renameItem, _downloadFile, _copyPathToClipboard,
};
// #244: grid/list rendering, the thumbnail queue (incl. the video-thumb cache)
// and the Finder-style sort menu live in ./files/render.js. files/video.js and
// files/contextmenu.js still reach _fmPumpThumbs / _fmObserveThumbs /
// _fmCloseSortMenu through this module, so they are re-exported here (the cycle
// is safe — see the note in files/render.js).
import { fmSortBy, fmToggleSortMenu, _fmPumpThumbs, _fmObserveThumbs, _fmCloseSortMenu } from './files/render.js';
export { _fmPumpThumbs, _fmObserveThumbs, _fmCloseSortMenu };

// #246: keyboard shortcuts + type-ahead live in ./files/keyboard.js — imported
// here for the side effect (it registers the document-level keydown listener).
import './files/keyboard.js';
// #246: the directory loader + status-bar chrome (selection stats, upload chip,
// storage footer) live in ./files/load.js; the breadcrumb/pathbar and history
// navigation live in ./files/navigation.js; upload queueing and the
// /ws/files/events socket live in ./files/events.js. app.js, fm-controls.js
// and the sibling files/*.js modules still reach the public names through this
// module, so they are re-exported here (the cycles are safe — every binding is
// only read inside function bodies; see the notes in each module).
import {
    fmLoad, _fmSyncActionButtons, _fmUpdateSelectionStatus, _fmRenderUploadChip,
} from './files/load.js';
import {
    fmShowCrumbMenu, fmPathbarClick, fmStartPathEdit, fmPathInputKey,
    fmPathInputBlur, fmNavigateTo, fmNavigateBack, fmNavigateForward,
    fmRefresh, _fmSyncNavButtons,
} from './files/navigation.js';
import { fmUploadFiles, _silentRefetch } from './files/events.js';
export { fmLoad, _fmSyncActionButtons, _fmUpdateSelectionStatus };
export { fmNavigateTo, fmRefresh };
export { fmUploadFiles, _silentRefetch };

export const fmWindowStates = new Map();

// The Code Editor is a Packages package now, so nothing is imported here.
// `app.js` owns resolution: it calls the installed package's provider
// (`window.__ethosEditorOpen`) and otherwise opens the package app icon.
export const openEditorForPath = (path) => {
    if (typeof window.openEditorForPath === 'function') { window.openEditorForPath(path); return; }
    if (path) window.__fmEditorCtx = { path };
    window.openApp?.('editor');
};

// ── Phone / narrow-viewport support (#35) ─────────────────────────────────────
// Below 768 px the shell is a phone layout: windows are full-screen (CSS), the
// sidebar is an off-canvas drawer, a single tap opens items and a long-press
// raises the context menu — touch has no right-click and double-tap is awkward.
export const FM_LONG_PRESS_MS = 450;
export function _fmIsNarrow() {
    return !!(window.matchMedia && window.matchMedia('(max-width: 768px)').matches);
}
// #228: touch-primary detection is input-based, not width-based. A phone in
// landscape, a tablet, or "Desktop site" mode can report a viewport wider than
// 768 px — there tap-to-open must still work, because double-click does not
// exist on touch. `(pointer: coarse) + (hover: none)` is the primary-input
// signal; the maxTouchPoints fallback covers engines that do not report the
// pointer media queries. Touchscreen laptops keep hover:hover/pointer:fine and
// therefore keep click-to-select / dblclick-to-open.
function _fmIsTouchPrimary() {
    if (!window.matchMedia) return false;
    if (window.matchMedia('(pointer: coarse)').matches && window.matchMedia('(hover: none)').matches) return true;
    const hasTouch = (navigator.maxTouchPoints || 0) > 0 || 'ontouchstart' in window;
    return hasTouch && !window.matchMedia('(hover: hover)').matches;
}
// Tap-to-open applies on narrow viewports OR any touch-primary device (#228).
export function _fmTapOpens() {
    return _fmIsNarrow() || _fmIsTouchPrimary();
}

// The Photos app is a Packages package now — without it `openApp('gallery')`
// renders a "not found" card, so fall back to the built-in preview panel.
export function _fmOpenGalleryOrPreview(path) {
    if (isPackageInstalled('ethos-photos')) { openApp('gallery'); return; }
    fmShowPreview(path, false);
}

// ── Persisted UI preferences (view mode / sort order / hidden files) ──────────
// Users expect a file manager to remember how they like it; previously every
// new window reset to grid + name-asc and forgot the hidden-files toggle.
function _fmPref(key, fallback) {
    try { const v = localStorage.getItem(key); return v === null ? fallback : v; } catch { return fallback; }
}
export function _fmSavePref(key, value) { try { localStorage.setItem(key, value); } catch { /* storage disabled */ } }
export function _fmLoadSortPref() {
    try {
        const v = JSON.parse(_fmPref('ethos-fm-sort', 'null'));
        if (v && typeof v.col === 'string') return { col: v.col, asc: v.asc !== false };
    } catch { /* corrupt preference — fall back to defaults */ }
    return { col: 'name', asc: true };
}
export function _fmSaveSortPref(state) {
    if (state) _fmSavePref('ethos-fm-sort', JSON.stringify({ col: state.sortCol || 'name', asc: state.sortAsc !== false }));
}

/** Decode the signed-in JWT payload (role + username claims); null when absent/corrupt. */
function _fmJwtPayload() {
    try {
        const token = localStorage.getItem('token') || '';
        const part = token.split('.')[1] || '';
        if (!part) return null;
        let b64 = part.replace(/-/g, '+').replace(/_/g, '/');
        while (b64.length % 4) b64 += '=';
        return JSON.parse(atob(b64));
    } catch (_) {
        return null;
    }
}

/** True when the signed-in JWT carries `role: admin` (admin-only trash overview). */
export function _fmIsAdmin() {
    return String(_fmJwtPayload()?.role || '') === 'admin';
}

// ── Non-admin start root (#91) ───────────────────────────────────────────────
// Non-admins are path-scoped to their own home (+ /mnt, /media): '/' — and even
// '/home' — answer 403, so a Files window must never start at either. The API
// resolves the caller's real home authoritatively (pwd.getpwnam, custom homes
// included) via /api/files/search-roots — the same endpoint core/file-picker.js
// uses. Until it answers, the JWT username gives the standard /home/<name>
// convention path_scope.home_dir itself falls back to.
let _fmHomePromise = null;
let _fmHomeCache = '';
function _fmJwtHome() {
    const u = String(_fmJwtPayload()?.username || '');
    return u ? '/home/' + u : '/home';
}
/** Synchronous best-known non-admin home: resolved cache, else JWT convention. */
export function _fmNonAdminStart() {
    return _fmHomeCache || _fmJwtHome();
}
/** Resolve (and cache) the caller's browsable home root via /api/files/search-roots. */
export function _fmResolveHome() {
    if (_fmIsAdmin()) return Promise.resolve('/');
    if (!_fmHomePromise) {
        _fmHomePromise = apiFetch('/api/files/search-roots')
            .then((r) => (r.ok ? r.json() : null))
            .then((d) => {
                const first = Array.isArray(d?.roots)
                    ? d.roots.find((r) => r && typeof r.path === 'string' && r.path.startsWith('/'))
                    : null;
                return first?.path || _fmJwtHome();
            })
            .catch((e) => { logWarn('Files: search-roots unavailable — falling back to JWT home', e?.message || ''); return _fmJwtHome(); });
    }
    return _fmHomePromise.then((h) => { _fmHomeCache = h; return h; });
}

function _getFmState(winId) {
    if (!fmWindowStates.has(winId)) {
        const view = _fmPref('ethos-fm-view', 'grid');
        const sort = _fmLoadSortPref();
        // Non-admins are scoped to their own home (+ /mnt, /media): '/' — and even
        // '/home' — would 403 into an error wall on every open (#91). Start at the
        // resolved home instead; admins keep '/'. The fmLoad scope-retry and the
        // _restoredPath fallback still heal stale or out-of-scope paths.
        const startPath = _fmIsAdmin() ? '/' : _fmNonAdminStart();
        fmWindowStates.set(winId, {
            path: startPath, viewMode: view === 'list' ? 'list' : 'grid', selected: new Set(), clipboard: null,
            clipboardOp: null, history: [startPath], historyIndex: 0, contextMenu: null,
            sortCol: sort.col, sortAsc: sort.asc, _rootEl: null,
            _showHidden: _fmPref('ethos-fm-hidden', '0') === '1',
            _trashScope: 'mine',
        });
    }
    return fmWindowStates.get(winId);
}

function _getFocusedWindowId() {
    let bestWin = null, bestZ = -1;
    for (const [k, v] of openWindows.entries()) {
        if (v.appId === 'files' && v.zIndex > bestZ) { bestWin = k; bestZ = v.zIndex; }
    }
    return bestWin || null;
}

export function _getActiveFmRoot() {
    const winId = _getFocusedWindowId();
    if (winId) {
        const w = openWindows.get(winId);
        if (w) return w.element.querySelector('.fm-container') || w.element;
    }
    // #350: the card-shell variant (#152 — the default on phone viewports)
    // renders apps into `.shell-card-body` and never registers them in
    // `openWindows`, so the window lookup above finds nothing and every FM
    // action that resolves its root through here (tap-to-open, selection,
    // navigation, breadcrumb, WS refresh) silently did nothing on phones.
    // Fall back to the focused card's container; with exactly one mounted FM
    // container (the single-window phone case) use that one.
    const focusedCard = document.querySelector('.shell-card.is-focused .fm-container');
    if (focusedCard) return focusedCard;
    const all = document.querySelectorAll('.fm-container');
    return all.length === 1 ? all[0] : null;
}

export const svgIcon = (path, size) => `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;

/**
 * Mount host for FM overlays (preview panel, properties dialog).
 * Classic shell: the app window. Card shell (#350): cards live inside
 * `#shell-cards` (`position: fixed; z-index: 90` — below the topbar's 100),
 * so an overlay mounted in a card is trapped under the topbar and its close
 * button becomes unclickable. Fall back to `document.body` instead: the
 * overlays are fixed/absolute with z ≥ 4500, so they render viewport-wide
 * above the topbar from there (same host the video player already uses).
 */
export function _fmOverlayHost(root) {
    if (!root) return document.querySelector('.app-window');
    return root.closest('.app-window') || document.body;
}

export function _getFmStateForRoot(root) {
    const winId = root?.dataset?.fmWin || (root?.closest && root.closest('[data-fm-win]')?.dataset?.fmWin);
    return winId ? _getFmState(winId) : null;
}

// ── Shared clipboard (all Files windows) ──────────────────────────


const FM_DENSITY_KEY = 'ethos-fm-density';

export function _fmDensity() { try { return localStorage.getItem(FM_DENSITY_KEY) || 'small'; } catch { return 'small'; } }
export function fmSetDensity(mode) {
    if (!['small', 'medium', 'large'].includes(mode)) mode = 'small';
    try { localStorage.setItem(FM_DENSITY_KEY, mode); } catch {}
    document.querySelectorAll('.fm-content').forEach(el => {
        el.classList.remove('fm-size-small', 'fm-size-medium', 'fm-size-large');
        if (mode !== 'medium') el.classList.add('fm-size-' + mode);
    });
    const labels = { small: 'compact', medium: 'cozy', large: 'comfortable' };
    document.querySelectorAll('[data-testid="fm-density-btn"]').forEach(btn => { btn.title = `Density: ${labels[mode]} (click to change)`; });
}
export function fmToggleDensity() {
    const order = ['small', 'medium', 'large'];
    fmSetDensity(order[(order.indexOf(_fmDensity()) + 1) % order.length]);
}

export function _fmShortDate(ts) { return ts ? new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : ''; }
export function _fmFullDate(ts) { const d = new Date(ts * 1000); return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) + ', ' + d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }); }

// Empty-folder state — a dead end without a call to action, so offer the two
// things a user actually wants here. Hidden in read-only folders.
const _FM_EMPTY_ICON = '<svg width="76" height="76" viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="2" '
    + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M6 17a3 3 0 0 1 3-3h13l4 5h25a3 3 0 0 1 3 3v27a3 3 0 0 1-3 3H9a3 3 0 0 1-3-3z"/>'
    + '<path d="M6 26h52" opacity=".55"/></svg>';
export const _FM_EMPTY_STATE_HTML = '<div class="fm-empty-state">' +
    `<div class="fm-empty-ic">${_FM_EMPTY_ICON}</div>` +
    '<div class="fm-empty-title">This folder is empty</div>' +
    '<div class="fm-empty-sub">Drop files here to upload</div>' +
    '<div style="display:flex;gap:8px;margin-top:6px;">' +
    `<button class="fm-act-btn fm-empty-create" data-action="fm-new-folder">${uiIcon('plus', ICON_SIZES.md)} New folder</button>` +
    `<button class="fm-act-btn fm-empty-create" data-action="fm-upload-click">${uiIcon('arrowUp', ICON_SIZES.md)} Upload files</button>` +
    '</div></div>';

// ── Delegated actions (#212) ─────────────────────────────────────────────────
// Templates declare *what* is clickable (data-action and the per-event
// data-*-action attributes), never how to call it — inline event-handler
// attributes forced every function they referenced onto window (#30). One
// listener per event type on the persistent .fm-container replaces them:
// closest() picks the nearest action element, so nested actions (a crumb
// inside the path bar) fire exactly once. Input-level events use their own
// attribute namespaces because a single input can carry several of them.
function _fmWireActions(root) {
    delegate(root, 'click', '[data-action]', {
        'fm-navigate': (_e, el) => fmNavigateTo(el.dataset.path || ''),
        'fm-select': (e, el) => { e.stopPropagation(); fmSelectItem(el.dataset.name || '', e); },
        'fm-toggle-sidebar': () => toggleSidebar(),
        'fm-nav-back': () => fmNavigateBack(),
        'fm-nav-forward': () => fmNavigateForward(),
        'fm-pathbar': (e) => fmPathbarClick(e),
        'fm-path-edit': () => fmStartPathEdit(),
        'fm-search-clear': () => {
            const i = root.querySelector('.fm-search-input');
            if (i) { i.value = ''; fmSearch(); i.focus(); }
        },
        'fm-upload-click': () => { const inp = root.querySelector('input.fm-file-input'); if (inp) inp.click(); },
        'fm-upload-folder-click': () => { const inp = root.querySelector('input.fm-folder-input'); if (inp) inp.click(); },
        'fm-new-folder': () => fmNewFolder(),
        'fm-copy': () => fmCopySelected(),
        'fm-cut': () => fmCutSelected(),
        'fm-paste': () => fmPaste(),
        'fm-zip': () => fmZipSelected(),
        'fm-refresh': () => fmRefresh(),
        'fm-toggle-hidden': () => fmToggleHidden(),
        'fm-toggle-density': () => fmToggleDensity(),
        'fm-view-mode': (_e, el) => fmSetViewMode(el.dataset.mode === 'list' ? 'list' : 'grid'),
        'fm-sort-menu': (e, el) => fmToggleSortMenu(e, el),
        'fm-star-folder': () => fmToggleCurrentFolderFavorite(),
        'fm-sort-col': (_e, el) => fmSortBy(el.dataset.col || 'name'),
        'fm-crumb-more': (e, el) => fmShowCrumbMenu(e, el),
        'fm-search-open-result': (e, el) => {
            e.stopPropagation();
            // Ctrl/Cmd+click selects the result instead of navigating, so a
            // search-view selection can be zipped/copied like any other (#523).
            // Plain click keeps the documented "open containing folder" flow.
            if (e.ctrlKey || e.metaKey) { fmSelectItem(el.dataset.name || '', e); return; }
            fmSearchOpenResult(el.dataset.parent || '/');
        },
        'fm-trash-open': () => fmOpenTrash(),
        'fm-trash-scope': () => fmTrashToggleScope(),
        'fm-trash-empty': (_e, el) => fmEmptyTrash(el.dataset.all === 'true'),
        'fm-trash-restore': (_e, el) => fmTrashRestore(el.dataset.name || '', el.dataset.owner || undefined),
        'fm-trash-delete': (_e, el) => fmTrashPermanentDelete(el.dataset.name || '', el.dataset.owner || undefined),
    });
    delegate(root, 'dblclick', '[data-dblclick-action]', {
        'fm-open': (e, el) => { e.stopPropagation(); fmOpenItem(el.dataset.name || '', el.dataset.isdir === 'true'); },
        'fm-search-open-file': (_e, el) => fmSearchOpenFile(el.dataset.path || '', el.dataset.isdir === 'true'),
    });
    delegate(root, 'contextmenu', '[data-contextmenu-action]', {
        'fm-item-context': (e, el) => fmShowItemContextMenu(e, el.dataset.path || '', el.dataset.name || '', el.dataset.isdir === 'true'),
    });
    delegate(root, 'keydown', '[data-keydown-action]', {
        'fm-path-key': (e) => fmPathInputKey(e),
        'fm-search-key': (e, el) => {
            if (e.key === 'Enter') fmSearch();
            else if (e.key === 'Escape') { el.value = ''; fmSearch(); }
        },
    });
    delegate(root, 'input', '[data-input-action]', {
        'fm-search-input': (_e, el) => fmSearchInput(el),
    });
    delegate(root, 'change', '[data-change-action]', {
        'fm-upload-files': (_e, el) => fmUploadFiles(el.files),
        // Folder upload (#510): the FileList carries webkitRelativePath per
        // file — startUpload keeps those paths and the backend recreates the
        // folder tree under the current directory.
        'fm-upload-folder-files': (_e, el) => fmUploadFiles(el.files),
    });
    delegate(root, 'focusout', '[data-focusout-action]', {
        'fm-path-blur': (e) => fmPathInputBlur(e),
    });
}

// ── File Manager initialization ──────────────────────────────────────────────

export function initFileManager(body) {
    const winEl = body.closest('.app-window'); let winId = null;
    for (const [id, w] of openWindows) { if (w.element === winEl) { winId = id; break; } }
    winId = winId || 'unknown';
    if (!fmWindowStates.has(winId)) _getFmState(winId);
    const state = fmWindowStates.get(winId);

    body.innerHTML = `
        <div class="fm-container" data-fm-win="${escapeAttr(winId)}">
            <aside class="fm-sidebar">
                <div class="fm-side-scroll" role="navigation" aria-label="Places" tabindex="0">
                    <div class="fm-section-header">Quick Access</div><div class="fm-sidebar-favorites"></div>
                    <div class="fm-section-divider"></div>
                    <div class="fm-section-header">Favorites</div><div class="fm-sidebar-favs" data-testid="fm-sidebar-favorites"></div>
                    <div class="fm-section-divider"></div>
                    <div class="fm-section-header">Shared with me</div><div class="fm-sidebar-shared" data-testid="fm-sidebar-shared"></div>
                    <div class="fm-section-divider"></div>
                    <div class="fm-section-header fm-trash-drop" data-fm-trash="1" data-action="fm-trash-open" style="cursor:pointer;" title="Open Trash — drag files here to move them to Trash">${uiIcon('trash', ICON_SIZES.lg)} Trash</div><div class="fm-sidebar-trash" style="min-height:4px;"></div>
                    <div class="fm-section-divider"></div>
                    <div class="fm-section-header">Removable</div><div class="fm-sidebar-usb" style="min-height:8px;"></div>
                    <div class="fm-section-divider"></div>
                    <div class="fm-section-header">Mounts</div><div class="fm-sidebar-devices"></div>
                </div>
                <div class="fm-side-storage" data-testid="fm-side-storage" title="Volume usage">
                    <div class="fm-side-storage-bar"><div class="fm-side-storage-fill" style="width:0%"></div></div>
                    <div class="fm-side-storage-text">—</div>
                </div>
            </aside>
            <main class="fm-main">
                <div class="fm-toolbar">
                    <div class="fm-toolbar-nav">
                        <button class="fm-nav-btn" data-action="fm-toggle-sidebar" title="Toggle sidebar" aria-label="Toggle sidebar">${svgIcon('<line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/>', 18)}</button>
                    <div style="width:1px;height:24px;background:var(--fm-border);margin:0 4px;"></div>
                    <button class="fm-nav-btn" data-testid="fm-nav-back" data-action="fm-nav-back" title="Back (Alt+←)" aria-label="Back">${svgIcon('<polyline points="15,4 9,12 15,20"/>', 18)}</button>
                    <button class="fm-nav-btn" data-testid="fm-nav-forward" data-action="fm-nav-forward" title="Forward (Alt+→)" aria-label="Forward">${svgIcon('<polyline points="9,4 15,12 9,20"/>', 18)}</button>
                    <div class="fm-pathbar" data-testid="fm-pathbar" data-action="fm-pathbar" title="Ctrl+L — type a path">
                        <div class="fm-path-crumbs fm-breadcrumb" role="navigation" aria-label="Current folder"></div>
                        <input class="fm-path-input" spellcheck="false" autocomplete="off" aria-label="Path" placeholder="/path/to/folder" data-keydown-action="fm-path-key" data-focusout-action="fm-path-blur">
                        <button type="button" class="fm-path-edit" data-testid="fm-path-edit" title="Edit path (Ctrl+L)" aria-label="Edit path" data-action="fm-path-edit">${svgIcon('<path d="M17 3a2.85 2.83 0 114 4L7.5 20.5 2 22l1.5-5.5z"/>', 13)}</button>
                    </div>
                        <div class="fm-search-box" role="search">
                            <span style="display:flex;color:var(--fm-secondary);">${svgIcon('<circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.5" y2="16.5"/>', 14)}</span>
                            <input type="text" id="fm-search-input-${winId}" class="fm-search-input" placeholder="Search files..." data-keydown-action="fm-search-key" data-input-action="fm-search-input">
                            <button type="button" class="fm-search-clear" data-testid="fm-search-clear" style="display:none" title="Clear search" data-action="fm-search-clear">&times;</button>
                        </div>
                    </div>
                    <div class="fm-toolbar-actions">
                        <button class="fm-nav-btn" data-testid="fm-upload-btn" data-action="fm-upload-click" title="Upload files" aria-label="Upload files">
                            ${svgIcon('<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2 2v-4"/><polyline points="17,8 12,3 7,8"/><line x1="12" y1="3" x2="12" y2="15"/>', 16)}
                        </button>
                        <input type="file" class="fm-file-input" style="display:none" multiple data-change-action="fm-upload-files">
                        <button class="fm-nav-btn" data-testid="fm-upload-folder-btn" data-action="fm-upload-folder-click" title="Upload folder" aria-label="Upload folder">
                            ${svgIcon('<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4l2 2.5h8.5A1.5 1.5 0 0 1 20.5 10v7.5A1.5 1.5 0 0 1 19 19H4.5A1.5 1.5 0 0 1 3 17.5Z"/><path d="M12 16.5V10"/><path d="m9.2 12.6 2.8-2.8 2.8 2.8"/>', 16)}
                        </button>
                        <input type="file" class="fm-folder-input" style="display:none" webkitdirectory data-change-action="fm-upload-folder-files">
                        <button class="fm-nav-btn" data-testid="fm-new-folder-btn" data-action="fm-new-folder" title="New folder" aria-label="New folder">${svgIcon('<path d="M12 5v14M5 12h14"/>', 16)}</button>
                        <div style="width:1px;height:20px;background:var(--fm-border);margin:0 3px;"></div>
                        <button class="fm-nav-btn" data-testid="fm-copy-btn" data-action="fm-copy" title="Copy selected items (Ctrl+C)" aria-label="Copy selected items (Ctrl+C)">
                            ${svgIcon('<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/>', 16)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-cut-btn" data-action="fm-cut" title="Cut selected items (Ctrl+X)" aria-label="Cut selected items (Ctrl+X)">
                            ${svgIcon('<path d="M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z"/>', 16)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-paste-btn" data-action="fm-paste" title="Paste from clipboard (Ctrl+V)" aria-label="Paste from clipboard (Ctrl+V)">
                            ${svgIcon('<path d="M16 4h2a2 2 0 012 2v14a2 2 0 01-2 2H6a2 2 0 01-2-2V6a2 2 0 012-2h2"/><rect x="8" y="2" width="8" height="4" rx="1"/>', 16)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-zip-btn" data-action="fm-zip" title="Download selected as ZIP archive" aria-label="Download selected as ZIP archive">
                            ${svgIcon('<path d="M21 8v13H3V8"/><path d="M1 3h22v5H1z"/><path d="M10 12h4"/>', 16)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-refresh-btn" data-action="fm-refresh" title="Refresh file list (F5)" aria-label="Refresh file list (F5)">${svgIcon('<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>', 16)}</button>
                        <div class="fm-toolbar-spacer"></div>
                        <button class="fm-nav-btn ${state._showHidden ? 'active' : ''}" data-testid="fm-toggle-hidden" data-action="fm-toggle-hidden" title="${state._showHidden ? 'Hide' : 'Show'} hidden files" aria-label="${state._showHidden ? 'Hide' : 'Show'} hidden files" aria-pressed="${state._showHidden ? 'true' : 'false'}">
                            ${svgIcon('<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1.5" fill="currentColor"/><circle cx="4" cy="12" r="1.5" fill="currentColor"/>', 16)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-density-btn" data-action="fm-toggle-density" title="Density: compact (click to change)" aria-label="Density: compact (click to change)">
                            ${svgIcon('<rect x="3" y="3" width="18" height="4"/><rect x="3" y="10" width="18" height="4"/><rect x="3" y="17" width="18" height="4"/>', 16)}
                        </button>
                        <div style="width:1px;height:20px;background:var(--fm-border);margin:0 3px;"></div>
                        <div class="fm-segmented" role="group" aria-label="View mode">
                            <button class="fm-seg-btn ${state.viewMode === 'grid' ? 'active' : ''}" data-testid="fm-view-grid" data-action="fm-view-mode" data-mode="grid" title="Grid view" aria-label="Grid view" aria-pressed="${state.viewMode === 'grid' ? 'true' : 'false'}">
                                ${svgIcon('<rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/>', 15)}
                            </button>
                            <button class="fm-seg-btn ${state.viewMode === 'list' ? 'active' : ''}" data-testid="fm-view-list" data-action="fm-view-mode" data-mode="list" title="List view" aria-label="List view" aria-pressed="${state.viewMode === 'list' ? 'true' : 'false'}">
                                ${svgIcon('<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/>', 15)}
                            </button>
                        </div>
                        <button class="fm-nav-btn" data-testid="fm-sort-btn" data-action="fm-sort-menu" title="Sort by: Name — ascending" aria-label="Sort by: Name — ascending">
                            ${svgIcon('<path d="m3 16 4 4 4-4"/><path d="M7 20V4"/><path d="m21 8-4-4-4 4"/><path d="M17 4v16"/>', 15)}
                        </button>
                        <button class="fm-nav-btn" data-testid="fm-star-btn" data-action="fm-star-folder" title="Star / unstar this folder (Ctrl+D)" aria-label="Star / unstar this folder (Ctrl+D)">
                            ${svgIcon('<path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01z"/>', 16)}
                        </button>
                    </div>
                </div>
                <div class="fm-grid fm-content" aria-label="Folder contents"
                     role="group" tabindex="0"></div>
                <div class="fm-drop-zone" data-testid="fm-drop-zone">
                    <div class="fm-drop-zone-content">
                        <span class="fm-drop-icon">${uiIcon('folder', 32)}</span>
                        <span class="fm-drop-text">Drop files anywhere to upload</span>
                        <span class="fm-drop-hint">or use the Upload button above</span>
                    </div>
                </div>
                <footer class="fm-statusbar" role="status" aria-live="polite"><span class="fm-status-left"><span data-testid="fm-statusbar-ro" style="display:none;color:var(--ui-warn);">${uiIcon('lock', ICON_SIZES.sm)} read-only · </span><span data-testid="fm-statusbar-upload" class="fm-status-upload" style="display:none;" title="Upload status — click to open the upload panel"></span><span data-testid="fm-statusbar-selected" style="display:none;"></span><span data-testid="fm-statusbar-items">—</span></span><span class="fm-status-right"><span data-testid="fm-statusbar-free"></span></span></footer>
            </main></div>`;
    const container = body.querySelector('.fm-container');
    if (container && fmWindowStates.has(winId)) Object.assign(fmWindowStates.get(winId), { _rootEl: container });
    // #212: one set of delegated listeners per window replaces the inline
    // onclick/ondblclick/… string handlers in every template below.
    _fmWireActions(container);
    // Upload status chip: uploads are app-wide (one progress panel), so every
    // File Manager window mirrors the same summary; clicking it re-opens the panel.
    const uploadChip = container.querySelector('[data-testid="fm-statusbar-upload"]');
    if (uploadChip) {
        uploadChip.addEventListener('click', () => showUploadPanel());
        _fmRenderUploadChip(container, getUploadStatus());
    }
    // Click on empty area clears the selection
    const contentEl = container.querySelector('.fm-content');
    if (contentEl) {
        contentEl.addEventListener('click', (e) => {
            const st = _getFmStateForRoot(container);
            // A marquee drag ends with a click on the empty background — keep the
            // items it just selected instead of clearing them again.
            if (st && st._marqueeJustDragged) { st._marqueeJustDragged = false; return; }
            if (e.target === contentEl || e.target.classList.contains('fm-grid') || e.target.classList.contains('fm-list-table')) {
                if (st && st.selected.size > 0) { st.selected.clear(); st._anchorName = null; fmRenderGridItems(); }
            }
        });
        // Right-click on empty space → New Folder / New File / Paste / Refresh menu
        contentEl.addEventListener('contextmenu', (e) => fmShowItemContextMenuOrBackground(e, container));
    }
    // Touch support (#35): long-press context menu + single-tap-to-open on phones.
    _fmWireTouch(container);
    // Apply persisted density preference (default: compact)
    const _density = _fmDensity();
    if (_density === 'small') contentEl.classList.add('fm-size-small');
    else if (_density === 'large') contentEl.classList.add('fm-size-large');

    // Open a specific path if requested (e.g. "Open in New Window"), otherwise
    // reopen the folder this browser last looked at — a file manager that forgets
    // where you were is a daily papercut. Core callers use `core/app-links.js`;
    // the `__fmPendingPath` global stays as the package-facing contract.
    const appCtx = consumeContext('files');
    const requestedPath = appCtx?.path || window.__fmPendingPath || null;
    if (window.__fmPendingPath) delete window.__fmPendingPath;
    if (requestedPath) fmSetPendingPath(requestedPath);
    const pendingPath = fmConsumePendingPath();
    if (pendingPath) { state.path = pendingPath; state.history = [pendingPath]; state.historyIndex = 0; }
    else if (!state._openedOnce) {
        const last = _fmPref('ethos-fm-last-path', null);
        if (last && last !== state.path) {
            state.path = last; state.history = [last]; state.historyIndex = 0; state._restoredPath = true;
        }
    }
    state._openedOnce = true;
    _fmSyncNavButtons(container, state);

    // Initialize drag-and-drop upload (T-FM3)
    _initFmDragDrop(container);
    _initFmItemDnd(container);
    _initFmMarquee(container);
    fmLoadFavorites();
    fmLoadShared();
    if (!_fmIsAdmin()) {
        // Warm the resolved-home cache so the sidebar "Home" entry and any scope-403
        // retry land on the real directory even for custom home dirs (#91).
        _fmResolveHome();
    }
    // Load into THIS window explicitly. A bare fmLoad() resolves the "active"
    // window by z-index, and a freshly opened second window was not always the
    // topmost one yet — the listing (and its state) then landed in the other
    // File Manager window and the new one stayed blank.
    fmLoad(undefined, container);
}

// ── File operations (refactored to use proper backend endpoints) ─────────────

export function fmSelectItem(name, e) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (!name || name === '..') return;  // '..' is never selectable
    const ctrl = e && (e.ctrlKey || e.metaKey);
    const shift = e && e.shiftKey;
    if (shift && state._anchorName) {
        // Range select between anchor and clicked item (visual order), keeps other ctrl-selected items
        const names = [...root.querySelectorAll('.fm-content .fm-file-item, .fm-content .fm-list-row')]
            .map(el => el.dataset?.name || el.getAttribute('data-name')).filter(Boolean);
        const a = names.indexOf(state._anchorName), b = names.indexOf(name);
        if (a !== -1 && b !== -1) {
            const [lo, hi] = a < b ? [a, b] : [b, a];
            const range = names.slice(lo, hi + 1).filter(n => n && n !== '..');
            if (ctrl) range.forEach(n => state.selected.add(n));
            else state.selected = new Set(range);
        }
    } else if (ctrl) {
        if (state.selected.has(name)) state.selected.delete(name);
        else state.selected.add(name);
        state._anchorName = name;
    } else {
        // A plain click always replaces the selection — the old `size > 1` guard
        // left the previous item selected when exactly one row was selected, so
        // e.g. Copy grabbed an extra (invisible) file.
        state.selected.clear();
        state.selected.add(name);
        state._anchorName = name;
    }
    fmRenderGridItems();
}

function _getImageIndex(fullPath) {
    // #350: resolve through the active root so the card shell (no openWindows
    // entry) also opens the gallery at the tapped image instead of index 0.
    const _root = _getActiveFmRoot();
    const state = _root ? _getFmStateForRoot(_root) : null;
    if (state?._imagePaths && state._imagePaths.length > 0) {
        return state._imagePaths.indexOf(fullPath);
    }
    return 0;
}

// ── File format detection (T-ED): shared by double-click dispatch, the
// context menu and the preview so more formats open/preview/edit consistently.
export const _IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.cr2', '.cr3', '.nef', '.arw', '.dng', '.orf', '.rw2']);
export const _AUDIO_EXTS = new Set(['.mp3', '.ogg', '.oga', '.wav', '.flac', '.aac', '.m4a', '.opus', '.wma']);
export const _VIDEO_EXTS = new Set(['.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv', '.m4v', '.wmv', '.ts', '.mts']);

// Extended plain-text/code list — languages, markup and config formats.
const _TEXT_EXTS = new Set([
    // core text & web
    '.txt', '.md', '.log', '.rst', '.html', '.htm', '.css', '.scss', '.json', '.xml', '.csv',
    // scripting & compiled languages
    '.py', '.js', '.ts', '.jsx', '.tsx', '.vue', '.svelte', '.sh', '.bash', '.zsh', '.fish',
    '.rb', '.go', '.rs', '.c', '.cpp', '.h', '.hpp', '.java', '.php', '.swift', '.kt', '.kts',
    '.scala', '.groovy', '.pl', '.pm', '.lua', '.r', '.m', '.mm', '.dart', '.ex', '.exs',
    '.erl', '.hs', '.ml', '.clj', '.cs', '.fs', '.vb', '.ps1', '.bat', '.cmd', '.asm',
    // data, config & infra formats
    '.yaml', '.yml', '.toml', '.env', '.conf', '.cfg', '.ini', '.sql', '.properties',
    '.gradle', '.cmake', '.tf', '.hcl', '.proto', '.graphql', '.gql', '.prisma',
    // markup, docs & misc
    '.tex', '.bib', '.org', '.adoc', '.sol', '.f90', '.for', '.ada', '.adb', '.cob',
    '.pas', '.dpr', '.jsp', '.asp', '.cgi', '.s',
]);

// Special file names that are plain text regardless of extension.
const _TEXT_FILENAMES = new Set([
    'makefile', 'dockerfile', 'cmakelists.txt', '.gitignore', '.htaccess', '.editorconfig',
    '.envrc', '.npmrc', '.yarnrc', 'license', 'licence', 'readme', 'changelog', 'authors',
]);

export function _fmIsTextFile(name) {
    if (!name) return false;
    const lower = name.toLowerCase();
    if (_TEXT_FILENAMES.has(lower)) return true;
    const ext = '.' + lower.split('.').pop();
    return _TEXT_EXTS.has(ext);
}

// Double-click to open: folder → navigate, file → preview / video / gallery / download
export function fmOpenItem(name, isDir) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (!name || name === '..') { if (isDir) fmGoUp(); return; }
    if (isDir) { fmNavigateTo(_fmJoin(state.path, name)); return; }
    // File — dispatch by type
    let fullPath = _fmJoin(state.path, name);
    const item = root.querySelector(`.fm-file-item[data-path="${CSS.escape(fullPath)}"]`);
    if (item?.getAttribute('data-path')) fullPath = item.getAttribute('data-path');
    const ext = '.' + (fullPath.split('/').filter(Boolean).pop() || '').toLowerCase().split('.').pop();
    if (_IMAGE_EXTS.has(ext)) {
        const imgFiles = [];
        root.querySelectorAll('.fm-file-item, .fm-list-row').forEach(el => {
            const p = el.dataset.path || '';
            const n = el.dataset.name || '';
            const dAttr = el.getAttribute('data-isdir') ?? el.getAttribute('data-isDir');
            if (dAttr === 'true' || dAttr === true || !p) return;
            const ex = '.' + p.split('/').filter(Boolean).pop().toLowerCase().split('.').pop();
            if (_IMAGE_EXTS.has(ex)) imgFiles.push({ name: n, path: p, is_dir: false });
        });
        window.__fmGalleryCtx = { dir: state.path, files: imgFiles, index: _getImageIndex(fullPath) };
        _fmOpenGalleryOrPreview(fullPath);
    } else if (_VIDEO_EXTS.has(ext)) {
        fmOpenVideoPlayer(fullPath);
    } else if (_AUDIO_EXTS.has(ext) || ext === '.pdf') {
        // Audio and PDF open in the side panel instead of a dead-end toast.
        fmShowPreview(fullPath, false);
    } else if (_fmIsTextFile(name)) {
        fmShowPreview(fullPath, false);
    } else if (_isArchivePath(fullPath)) {
        _extractArchive(fullPath);
    } else {
        addNotification(`Opening ${name}...`, 'info');
    }
}
export function fmGoUp() { const root = _getActiveFmRoot(); if (!root) return; const state = _getFmStateForRoot(root); if (state && state.path !== '/') { const parent = state.path.substring(0, state.path.lastIndexOf('/')) || '/'; fmNavigateTo(parent); } }
// Surface the server's error detail (e.g. the permission explanation) instead of a bare HTTP status,
// and mirror it into the unified log (#397) so file-operation failures are replayable from the Log Viewer.
async function _fmReportError(r) {
    const detail = await readErrorDetail(r);
    logError(`Files: request failed (HTTP ${r.status})`, `${r.url || ''} — ${detail}`.trim());
    addNotification(detail, 'error');
}
export async function fmNewFolder() { const root = _getActiveFmRoot(); if (!root) return; const name = await showPrompt('New Folder', 'Enter folder name:'); if (name) { apiFetch('/api/files/mkdir', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ path: _fmJoin(_getFmStateForRoot(root).path, name) }) }).then(r => r.ok ? fmLoad() : _fmReportError(r)).catch(e => addNotification(e.message, 'error')); } }
export async function fmNewFile() { const root = _getActiveFmRoot(); if (!root) return; const name = await showPrompt('New File', 'Enter file name:'); if (name) { apiFetch('/api/files/touch', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ path: _fmJoin(_getFmStateForRoot(root).path, name) }) }).then(r => r.ok ? fmLoad() : _fmReportError(r)).catch(e => addNotification(e.message, 'error')); } }

// Soft delete (move to trash) — one op-tracked request, confirmation for every delete.

/**
 * Resolve every selected name to its absolute path, preferring the row's
 * authoritative `data-path`. Resolving by name alone picked the first match in
 * the search results — two files with the same name in different folders made
 * Delete hit the wrong one.
 */
export function _fmResolveSelectedPaths(state, root) {
    const out = [];
    for (const name of state.selected) {
        if (!name || name === '..') continue;
        let path = null;
        if (root) {
            const el = root.querySelector(`[data-name="${CSS.escape(name)}"][data-path]`);
            path = el ? el.getAttribute('data-path') : null;
        }
        out.push(path || _fmJoin(state.path, name));
    }
    return out;
}

/** Refresh the window a deletion came from without leaving its view. */
function _fmRefreshAfterDelete(root, state) {
    if (!root || !state) return;
    if (state._inTrash) { fmOpenTrash(); return; }
    if (state._searchTerm) { fmSearch(); return; }  // stay in the search results
    state.selected.clear();
    _fmUpdateSelectionStatus(root, state);
    _silentRefetch(root);
    fmLoadFavorites();  // a deleted folder must also leave the Favorites sidebar
}

/**
 * Move items to Trash through the background op endpoint.
 *
 * Used by the Delete key / context menu, drag-to-Trash and the desktop Trash
 * icon. One request per batch → one progress card and one summary toast with
 * the server's reason for every item that could not be moved.
 */
export async function fmTrashPaths(paths, root = null) {
    const list = (Array.isArray(paths) ? paths : []).filter(Boolean);
    if (!list.length) return null;
    const targetRoot = root || _getActiveFmRoot();
    const state = targetRoot ? _getFmStateForRoot(targetRoot) : null;
    if (state && state._canWrite === false) {
        addNotification('Read-only folder — items cannot be deleted here', 'error');
        return null;
    }
    if (state && state._deleteBusy) {
        addNotification('A delete operation is already running', 'warning');
        return null;
    }
    const what = list.length === 1 ? `"${_fmBasename(list[0])}"` : `${list.length} items`;
    const ok = await showModalConfirm('Move to Trash',
        `Move ${what} to Trash?${list.length === 1 ? ' A folder is moved with all its contents.' : ' Folders are moved with all their contents.'}`);
    if (!ok) return null;
    if (state) state._deleteBusy = true;
    try {
        const resp = await apiFetch('/api/files/trash/batch', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ paths: list }),
        });
        if (!resp.ok) {
            const detail = await readErrorDetail(resp, `HTTP ${resp.status}`);
            logError('Files: Trash batch rejected', `HTTP ${resp.status} — ${detail}`);
            addNotification(detail, 'error');
            return null;
        }
        const { op_id: opId } = await resp.json();
        if (!opId) { logError('Files: Trash operation could not start', 'no op_id in response'); addNotification('Could not start the Trash operation', 'error'); return null; }
        const result = await _trackFileOp(opId, list.length, 'trash', { deferMs: 600 });
        if (!result) return null;
        _fmReportOpResult(result, 'Move to Trash', 'moved to Trash');
        if (targetRoot) _fmRefreshAfterDelete(targetRoot, state);
        else document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
        return result;
    } catch (e) {
        logError('Files: Trash operation failed', e?.message || String(e));
        addNotification(e.message, 'error');
        return null;
    } finally {
        if (state) state._deleteBusy = false;
    }
}

/** Move the current selection (or explicit paths) to Trash. */
export function fmDeleteSelected(paths) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const targets = Array.isArray(paths) && paths.length ? paths : _fmResolveSelectedPaths(state, root);
    if (!targets.length) return addNotification('No items selected', 'info');
    return fmTrashPaths(targets, root);
}

// Hard delete selected items — confirmation for every delete, op-tracked.
export async function fmHardDeleteSelected(paths) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (state._canWrite === false) return addNotification('Read-only folder — items cannot be deleted here', 'error');
    if (state._deleteBusy) return addNotification('A delete operation is already running', 'warning');
    const targets = Array.isArray(paths) && paths.length ? paths : _fmResolveSelectedPaths(state, root);
    if (!targets.length) return addNotification('No items selected', 'info');

    // Summarize large selections so the confirm dialog stays compact
    const names = targets.map(_fmBasename);
    const where = state._searchTerm ? `matching "${state._searchTerm}"` : `in ${state.path}`;
    const items = names.length <= 8 ? `${names.join(', ')} ${where}` : `${names.length} item(s) ${where}`;
    const ok = await showModalConfirm('Permanently Delete',
        `Permanently delete ${items}? This cannot be undone — folders are removed with all their contents.`);
    if (!ok) return;

    state._deleteBusy = true;
    try {
        const resp = await apiFetch('/api/files/delete', {
            method: 'DELETE',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ paths: targets })
        });
        if (!resp.ok) {
            const detail = await readErrorDetail(resp, `HTTP ${resp.status}`);
            logError('Files: permanent delete rejected', `HTTP ${resp.status} — ${detail}`);
            addNotification(detail, 'error');
            return;
        }
        const { op_id: opId } = await resp.json();
        const result = await _trackFileOp(opId, targets.length, 'hard_delete', { deferMs: 400 });
        if (!result) return;  // tracking failed — user already notified
        _fmReportOpResult(result, 'Permanent delete', 'permanently deleted');
        _fmRefreshAfterDelete(root, state);
    } catch (e) {
        logError('Files: permanent delete failed', e?.message || String(e));
        addNotification(e.message, 'error');
    } finally {
        state._deleteBusy = false;
    }
}

function _fmBasename(p) { return p.split('/').filter(Boolean).pop() || ''; }
export function _fmJoin(dir, name) { return (dir === '/' ? '' : dir) + '/' + name; }
// Resolve a selected item's full path. Search results live outside state.path,
// so read the authoritative path from the rendered row (any view).
export function _fmResolveSelectedPath(state, root, name) {
    if (name && name !== '..' && root) {
        const el = root.querySelector(`[data-name="${CSS.escape(name)}"][data-path]`);
        const p = el ? el.getAttribute('data-path') : null;
        if (p) return p;
    }
    return _fmJoin(state.path, name);
}
export function fmSelectAll() { const root = _getActiveFmRoot(); if (!root) return; const state = _getFmStateForRoot(root); if (state) { const items = root.querySelectorAll('.fm-content .fm-file-item, .fm-content .fm-list-row'); for (const item of items) { const n = item.dataset?.name || item.getAttribute('data-name'); if (n && n !== '..') state.selected.add(n); } fmRenderGridItems(); } }

// #236: the context menu lives in ./files/contextmenu.js. files.js keeps the
// menu engine helpers (_closeContextMenu/_fmBuildContextMenu) imported here
// because the sort menu and the properties dialog close it too; app.js and the
// delegated row handlers reach the public menu functions through this module's
// re-export. The cycle is safe — contextmenu.js only reads these inside
// function bodies (same pattern as files/trash.js and files/search.js).
import {
    fmShowItemContextMenu, fmShowBackgroundContextMenu,
    fmShowItemContextMenuOrBackground, _closeContextMenu, _fmBuildContextMenu,
} from './files/contextmenu.js';
export { fmShowItemContextMenu, fmShowBackgroundContextMenu };

// #212: templates declare data-action / data-*-action and the delegated
// listeners in _fmWireActions() call these directly — no window.* bridges.

// ── Render selection visuals only ──
export function fmRenderGridItems(explicitRoot) { const root = explicitRoot || _getActiveFmRoot(); if (!root) return; const contentEl = root.querySelector('.fm-content'); if (!contentEl) return; const state = _getFmStateForRoot(root); if (!state) return; const items = contentEl.querySelectorAll('.fm-file-item, .fm-list-row, .fm-search-result'); items.forEach(item => { const n = item.dataset?.name || item.getAttribute('data-name'); if (!n || n === '..') return; const sel = state.selected.has(n); item.classList.toggle('selected', sel); if (item.hasAttribute('role')) item.setAttribute('aria-selected', String(sel)); });
    // Keep the status bar and toolbar in sync with the selection.
    _fmUpdateSelectionStatus(root, state);
    _fmSyncActionButtons(root, state);
}
