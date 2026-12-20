// EthOS NAS — core/globals.js (#30a / #213, reduced by #214, finalised by #215)
//
// The single documented home of the *intentional* `window.*` globals.
//
// Policy (issue #30, split children #212/#214/#215):
//   - Module code must not add new `window.x = …` assignments outside the
//     set documented below. New cross-module needs go through ES module
//     imports; only APIs that genuinely must live on `window` are listed here.
//   - Every entry names its owner (where it is assigned) and why it cannot be
//     module-scoped yet. Entries carry the follow-up ticket that removes or
//     migrates them — this list only ever shrinks or gains documented reasons.
//
// #214 (#30c) landed: app.js went from 42 `window.*` assignments to the
// intentional set below. Dead bridges (_closeAllWindows, _rawOpenApp,
// __openWindows/__fmWindowStates, unified-component re-exposes without
// callers) were removed; fm-controls.js and app.js now import their state
// directly; packages.js exports its action hooks as module bindings.
//
// #212 (#30b) landed: files.js templates declare data-action / data-*-action
// and one set of delegated listeners per .fm-container (core/delegate.js)
// replaces every inline onclick/ondblclick/… string handler; all ~47
// `window.fm*` assignments left the module. The `fm*` view bridges are
// re-exposed by app.js; files.js itself only writes the cross-repo hand-off
// slots documented below (#215 moved its search-debounce handle back to
// module scope). The remaining entries are the ones with real external
// callers — tests, core modules, or package UIs loaded as blob modules that
// share the page's window.
//
// #215 (#30d) landed: final audit of the P3-03 grep count. The three
// surviving cross-module / cross-repo hooks (__ethosProgressNoPanel,
// __fmGalleryCtx, __fmProjectCtx) are documented below; every remaining
// `window.*` assignment in frontend/static is now an entry here.

/**
 * Documented intentional `window.*` globals (name → metadata).
 * Frozen: adding an entry requires a reason + owner, never a silent new global.
 */
export const INTENTIONAL_GLOBALS = Object.freeze({
    // Theme toggle — assigned by the inline script in index.html *before* any
    // module loads, because the saved theme is applied pre-paint to avoid a
    // flash of the wrong theme (FOUC). The delegated topbar listener in app.js
    // (#213) calls it; moving it into a module would regress first paint.
    toggleTheme: {
        owner: 'frontend/index.html (inline theme script)',
        reason: 'must exist before module boot; applied pre-paint to avoid FOUC',
    },
    // ── Launcher bridge ────────────────────────────────────────────────────
    // App launcher — app.js maps app ids to their renderers (plus pkg-* and
    // alias handling) and exposes the wrapper on window. Core modules
    // (registry, app-links, command-palette, notification-center,
    // sharing-ui, package-ribbon), Playwright tests and desktop templates
    // call it by name; a module export cannot replace it because callers
    // span both sides of the module graph.
    openApp: {
        owner: 'frontend/static/app.js',
        reason: 'cross-module launcher bridge (core modules, tests, templates)',
    },
    // ── Notification / modal surfaces with external callers ────────────────
    addNotification: {
        owner: 'frontend/static/app.js',
        reason: 'ethos-photos package UI calls window.addNotification directly',
    },
    showPrompt: {
        owner: 'frontend/static/app.js',
        reason: 'driven by tests (test_modal_keyboard.py) and manual refresh',
    },
    showModalConfirm: {
        owner: 'frontend/static/app.js',
        reason: 'window-manager.js restart/reboot flows + tests call it by name',
    },
    pollUnreadCount: {
        owner: 'frontend/static/app.js',
        reason: 'exposed for tests / manual refresh (test_notifications.py)',
    },
    // ── File Manager bridges (#212: external callers only) ────────────────
    // files.js is fully delegated (data-action + core/delegate.js), so these
    // are the only fm* names that stay on window — each has a caller outside
    // the ES-module graph. app.js re-exposes them; files.js never assigns.
    fmNavigateTo: {
        owner: 'frontend/static/app.js',
        reason: 'core/app-links.js + ethos-packages/backup-manager call it',
    },
    fmOpenTrash: {
        owner: 'frontend/static/app.js',
        reason: 'core/desktop-trash.js opens the Trash view; tests drive it',
    },
    fmEmptyTrash: {
        owner: 'frontend/static/app.js',
        reason: 'core/desktop-trash.js empties the Trash via the app flow',
    },
    fmTrashPaths: {
        owner: 'frontend/static/app.js',
        reason: 'core/desktop-trash.js drop delegates here (same confirmation + op tracking)',
    },
    fmCloseVideoPlayer: {
        owner: 'frontend/static/app.js',
        reason: 'mobile-shell test tears the player down between checks',
    },
    // ── Cross-repo package bridges ─────────────────────────────────────────
    // Package UIs are loaded as blob modules sharing the page's window, so
    // these bridges cannot be ES-module imports: ethos-editor calls
    // openGitDiffFor, ethos-git-diff calls openEditorForPath (both repos
    // cross-reference each other through the shell).
    openEditorForPath: {
        owner: 'frontend/static/app.js',
        reason: 'ethos-git-diff package UI calls it; opens the editor window',
    },
    openGitDiffFor: {
        owner: 'frontend/static/app.js',
        reason: 'ethos-editor package UI calls it; opens the git-diff window',
    },
    // Data hand-off slots for the two bridges above: when the target package
    // window is not loaded yet, app.js parks the request here and the package
    // UI (loaded later as a blob module) picks it up on boot.
    __fmEditorCtx: {
        owner: 'frontend/static/app.js (files.js fallback)',
        reason: 'pending-open slot read by the ethos-editor package UI on boot',
    },
    __gitDiffRequest: {
        owner: 'frontend/static/app.js',
        reason: 'pending-open slot read by the ethos-git-diff package UI on boot',
    },
    refreshPackageIcons: {
        owner: 'frontend/static/app.js',
        reason: 'apps/packages.js calls it after install/update/uninstall (importing app.js would cycle)',
    },
    // ── File Manager → package hand-off slots (#215) ──────────────────────
    // files.js parks context for package UIs that load later as blob modules
    // sharing the page window; the package reads and clears the slot on boot.
    __fmGalleryCtx: {
        owner: 'frontend/static/apps/files.js',
        reason: 'ethos-photos package UI reads it to open the gallery at a file/dir',
    },
    __fmProjectCtx: {
        owner: 'frontend/static/apps/files.js',
        reason: 'ethos-editor package UI reads it to open a folder as a project',
    },
    // ── Progress-panel suppression (#215) ─────────────────────────────────
    // The Music PWA sets this before its modules run; core/progress.js and
    // music/offline.js check it to skip the desktop task panel. The desktop
    // shell and the standalone /music PWA are separate module graphs, so a
    // plain import cannot carry the flag.
    __ethosProgressNoPanel: {
        owner: 'frontend/static/music/music.js',
        reason: 'Music PWA suppresses the desktop progress task panel; read by core/progress.js + music/offline.js',
    },
});
