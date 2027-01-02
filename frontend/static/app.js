// EthOS NAS — Bootstrap (ES modules entry point). #239: imports + wiring only (pkg-* renderers → package-windows.js, topbar → core/topbar-metrics.js).
import { renderDesktopIcons, refreshDesktopIcons, initDesktopCtxMenu, initDesktopDropZone, initDesktopReorder, isAppVisible } from './core/registry.js';
import { initPackageRibbons } from './core/package-ribbon.js';
import { loadRemoteLayout, ensureTrashPinned } from './core/desktop-layout.js';
import { loadRemoteWallpaper } from './core/wallpaper.js';
import { initDesktopTrash, openTrashFromDesktop } from './core/desktop-trash.js';
import { delegate } from './core/delegate.js';
import { initAppDrawer, refreshPackageIcons } from './apps/app-drawer.js';
import { initCommandPalette } from './core/command-palette.js';
import { initI18n, t } from './core/i18n.js';
import { openApp as _openApp, initTopbarMenu, initWindowChrome, renderTaskbar } from './core/window-manager.js';
import { initTopbarMetrics } from './core/topbar-metrics.js';
// ── Unified Components (Task 3) ───────────────────────────────────────────────
import { showPrompt, showConfirm as showModalConfirm } from './core/modal.js';
import { addNotification, startNotificationPolling, pollUnreadCount } from './core/notification-center.js';
import { setContext } from './core/app-links.js';
// ── File Manager ──────────────────────────────────────────────────────────────
// #214/#212: only the fm* names with callers outside the module graph stay on
// window (documented in core/globals.js).
import {
    initFileManager, fmNavigateTo as _fmNavigateTo,
    fmOpenTrash as _fmOpenTrash, fmEmptyTrash as _fmEmptyTrash,
    fmTrashPaths as _fmTrashPaths, fmCloseVideoPlayer as _fmCloseVideoPlayer,
} from './apps/files.js';
// ── Apps ───────────────────────────────────────────────────────────────────────
import { renderProcessesPage } from './apps/processes.js';
import { renderLogsPage } from './apps/logs.js';
import { renderPackagesPage } from './apps/packages.js';
import { _renderGenericPackage, APP_ID_ALIASES } from './package-windows.js';
import { renderTerminalPage } from './apps/terminal.js';
import { renderSettingsPage } from './apps/settings.js';
import { renderOverviewPage } from './apps/overview.js';
import { renderStoragePage } from './apps/storage.js';
import { renderNetworkPage } from './apps/network.js';
import { renderSmartPage } from './apps/smart.js';
import { renderServicesPage } from './apps/services.js';
import { renderCronPage } from './apps/cron.js';
import { renderSearchPage } from './apps/search.js';
import { renderShareLinksPage } from './apps/share-links.js';
import { renderSharingPage } from './apps/sharing.js';
import { renderAuditPage } from './apps/audit.js';
import { renderAccessControlPage } from './apps/access-control.js';
import { openPodcastApp } from './apps/podcast.js';
import { renderCloudSyncPage } from './apps/cloud_sync.js';
import { renderWatchRulesPage } from './apps/watch_rules.js';
import { renderFimPage } from './apps/fim.js';
// ── Intentional window.* globals (#214 / #30c) — documented in core/globals.js;
// do not add new ones without a ticket.
window.addNotification = addNotification;   // ethos-photos calls it directly
window.showPrompt = showPrompt;             // driven by tests / manual refresh
window.showModalConfirm = showModalConfirm; // window-manager.js restart flows + tests
window.pollUnreadCount = pollUnreadCount;   // exposed for tests / manual refresh
const RENDERERS = {
    storage: renderStoragePage, overview: renderOverviewPage,
    files: initFileManager, terminal: renderTerminalPage, network: renderNetworkPage, settings: renderSettingsPage,
    processes: renderProcessesPage, logs: renderLogsPage, packages: renderPackagesPage,
    audit: renderAuditPage, smart: renderSmartPage, services: renderServicesPage, cron: renderCronPage,
    security: renderAccessControlPage, search: renderSearchPage,
    'shared-links': renderShareLinksPage, sharing: renderSharingPage,
    podcast: openPodcastApp,
    cloud_sync: renderCloudSyncPage,
    'watch-rules': renderWatchRulesPage,
    fim: renderFimPage,
};
function _openAppWrapper(appId) {
    const fn = RENDERERS[appId];
    if (fn) { _openApp(appId, fn); }
}

// ── File Manager bridges (#212) — callers outside the module graph; see core/globals.js.
window.fmNavigateTo = _fmNavigateTo;
window.fmOpenTrash = _fmOpenTrash;
window.fmEmptyTrash = _fmEmptyTrash;
window.fmTrashPaths = _fmTrashPaths;
window.fmCloseVideoPlayer = _fmCloseVideoPlayer;
window.openEditorForPath = (path) => {
    if (typeof window.__ethosEditorOpen === 'function') { window.__ethosEditorOpen(path); return; }
    if (path) window.__fmEditorCtx = { path };
    window.openApp('editor');
};
window.openGitDiffFor = (repo, path, side = 'changes') => {
    if (!repo) return;
    if (typeof window.__ethosGitDiffOpen === 'function') { window.__ethosGitDiffOpen(repo, path, side); return; }
    window.__gitDiffRequest = { repo, path, side };
    window.openApp('git-diff');
};

await initI18n(); // load locale catalogs before first paint
renderDesktopIcons();
loadRemoteLayout().then((layout) => {
    const seeded = ensureTrashPinned(); // seed Trash once per user (desktop is empty by design)
    if (layout || seeded) refreshDesktopIcons();
});
loadRemoteWallpaper();  // per-user desktop wallpaper (server is source of truth)
initDesktopCtxMenu();  // T-MW: event delegation for right-click context menu on desktop icons
initDesktopDropZone(); // App Drawer → desktop drag-and-drop (pin apps)
initDesktopReorder();  // drag desktop icons to reorder them

// #213 — index.html handlers became data-action attributes; delegated listeners own them.
delegate(document.querySelector('.topbar'), 'click', '[data-action="toggle-theme"]', {
    'toggle-theme': () => { if (typeof window.toggleTheme === 'function') window.toggleTheme(); },
});
delegate(document.getElementById('loginOverlay'), 'click', '[data-action="toggle-password-visibility"]', {
    'toggle-password-visibility': (_e, el) => {
        const p = document.getElementById('loginPassword');
        if (!p) return;
        const isVisible = p.type === 'password';
        p.type = isVisible ? 'text' : 'password';
        const pressed = p.type === 'text';
        el.setAttribute('aria-pressed', pressed);
        el.setAttribute('aria-label', pressed ? 'Hide password' : 'Show password');
        // Update icon: eye open vs eye closed
        const svg = el.querySelector('svg');
        if (svg) {
            if (pressed) {
                // show eye with slash (closed)
                svg.innerHTML = '<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/><path d="M9 9l6 6"/>';
            } else {
                // show eye open
                svg.innerHTML = '<path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/>';
            }
        }
    },
});

// Dynamic package icons (#239: loader in apps/app-drawer.js); Packages refreshes them via this window bridge.
refreshPackageIcons().catch(() => {});
window.refreshPackageIcons = refreshPackageIcons;

initAppDrawer();renderTaskbar(); // ensure the Show Applications button exists before any window opens
startNotificationPolling(); // opens /ws/notifications + 60 s safety-net badge poll
initDesktopTrash(); // Trash shortcut badge + drop-to-trash target
initPackageRibbons(); // right-edge ribbon for a pinned native package (if any)
initCommandPalette(); // Ctrl+K over apps + Settings sections

// The single window.openApp assignment (#214): pkg-* apps use the generic renderer.
window.openApp = function(appId) {
    const requested = appId;
    appId = APP_ID_ALIASES[appId] || appId;
    if (requested === 'systemd') setContext('services', { tab: 'systemd' });
    // Trash is a shortcut into Files, not a window app of its own.
    if (appId === 'trash') { openTrashFromDesktop(); return; }
    if (!isAppVisible(appId)) {
        addNotification(t('shell.admin_only'), 'info');
        return;
    }
    if (appId.startsWith('pkg-')) { _openApp(appId, (body) => _renderGenericPackage(appId, body)); return; }
    _openAppWrapper(appId);
};

initTopbarMetrics(); // topbar clock + CPU/RAM chip (#239: core/topbar-metrics.js)
initTopbarMenu();
initWindowChrome();  // immersive-mode edge strips that reveal the bars

// ── PWA service worker (TODO.md P3-14) — network-first; secure context only.
if ('serviceWorker' in navigator && window.isSecureContext) {
    window.addEventListener('load', () => {
        navigator.serviceWorker.register('/sw.js').catch((err) => {
            // Not fatal: the app works exactly as before without a worker.
            console.debug('[ethos] service worker not registered:', err?.message || err);
        });
    });
}