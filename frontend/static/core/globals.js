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
//       · small modules (packages/terminal/drawer/…)     → #215 (#30d)
//     As those tickets land, their intentional globals move into this file
//     and the entries below stay the canonical reference.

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
    // Desktop icon bridges — these exist only for the inline `ondragstart`
    // handler and context-menu cross-calls in core/registry.js. The inline
    // onclick/oncontextmenu handlers were removed in #213; dragstart and the
    // remaining window.* assignments leave with the template rework (#215).
    _onIconDragStart: {
        owner: 'frontend/static/core/registry.js',
        reason: 'inline ondragstart handler on desktop icons (removed in #215)',
    },
    _removeIcon: {
        owner: 'frontend/static/core/registry.js',
        reason: 'context-menu cross-call (module-scoped in #215)',
    },
});
