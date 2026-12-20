// EthOS NAS — core/globals.js (#30a / #213)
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
//   - The remaining app-level globals are tracked, not forgotten:
//       · apps/files.js  `window.fm*` + template bridges → #212 (#30b)
//       · app.js         unified-component exposures     → #214 (#30c)
//     #215 (#30d) landed: the small modules (packages/terminal/app-drawer/
//     registry/music) no longer add undocumented globals — their dead hooks
//     were removed, same-file callers module-scoped, and the few cross-module
//     ones documented below. The entries here stay the canonical reference.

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
    // App launcher bridge — app.js maps app ids to their renderers and exposes
    // the wrapper on window. Desktop context menus (core/registry.js) call it
    // by name, and icon templates keep calling it until #212 removes the last
    // template-side callers; #214 reduces the rest to module scope.
    openApp: {
        owner: 'frontend/static/app.js',
        reason: 'cross-module launcher bridge (registry context menus, templates until #212)',
    },
    _rawOpenApp: {
        owner: 'frontend/static/app.js',
        reason: 'raw window-manager opener behind the openApp bridge',
    },
    // Package action hooks — assigned by apps/packages.js, called by app.js's
    // generic package window (docker start/restart/stop buttons and the
    // uninstall job watcher). Cross-module consumers live in app.js, which
    // #214 reworks to import them directly; until then they stay on window.
    _pkgAction: {
        owner: 'frontend/static/apps/packages.js',
        reason: 'called by app.js generic package window; module-scoped when #214 lands',
    },
    _pkgWatchJob: {
        owner: 'frontend/static/apps/packages.js',
        reason: 'called by app.js uninstall flow; module-scoped when #214 lands',
    },
    // Progress-panel opt-out flag — set once by the standalone /music PWA
    // (music/music.js, before its modules boot) and read at runtime by
    // core/progress.js + music/offline.js: the phone PWA renders its own
    // progress UI and must not mount the desktop task panel. A module export
    // cannot replace it because the flag is a cross-page contract read before
    // any progress UI is created.
    __ethosProgressNoPanel: {
        owner: 'frontend/static/music/music.js',
        reason: 'standalone PWA opts out of the desktop progress panel; read at runtime by core/progress.js',
    },
});
