// EthOS NAS — core/globals.js (#30a / #213, reduced by #214)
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
// directly; packages.js exports its action hooks as module bindings. The
// remaining entries are the ones with real external callers — files.js inline
// handlers (until #212), tests, or package UIs loaded as blob modules that
// share the page's window.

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
    // ── File Manager bridges (inline handlers in files.js until #212) ──────
    // files.js templates still emit bare-name inline handlers
    // (onclick/ondblclick) for these; a bare name in an inline handler
    // resolves through window, so they cannot be module-scoped until #212
    // converts the templates to data-action + delegation.
    toggleSidebar: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmNavigateTo: {
        owner: 'frontend/static/app.js',
        reason: 'core/app-links.js + ethos-packages/backup-manager call it; files.js inline handler until #212',
    },
    fmOpenItem: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline ondblclick handler until #212',
    },
    fmNewFolder: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmCopySelected: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmCutSelected: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmPaste: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmSearch: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmUploadFiles: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212',
    },
    fmToggleHidden: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212 (defined in apps/fm-controls.js)',
    },
    fmSetViewMode: {
        owner: 'frontend/static/app.js',
        reason: 'files.js inline handler until #212 (defined in apps/fm-controls.js)',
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
        owner: 'frontend/static/app.js',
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
});
