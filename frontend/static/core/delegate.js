// EthOS NAS — event delegation helper (#30a / #213)
//
// Templates must describe *what* is clickable (a `data-action` attribute),
// never *how* to call it (inline `onclick="…"` string handlers). Inline
// handlers force every function they reference onto `window.*`, which blocks
// CSP and module encapsulation (issue #30). One delegated listener per
// container replaces them: the listener lives in module code, the template
// stays declarative.
//
// Usage:
//   import { delegate } from './delegate.js';
//   const detach = delegate(container, 'click', '[data-action="save"]', {
//       save: (event, el) => save(el),
//   });
//
// The map is keyed by the element's `data-action` value; handlers receive
// (event, element, dataset). `delegate()` returns a detach function.

/**
 * Attach one delegated listener for `type` on `root`.
 *
 * The action name is resolved per element as
 * `data-<type>-action` first (e.g. `data-dblclick-action`,
 * `data-contextmenu-action`, #212), falling back to the generic
 * `data-action`. One element can therefore carry a different action per
 * event type (select on click, open on dblclick, context menu on
 * right-click) without the listeners stepping on each other.
 *
 * @param {EventTarget|null|undefined} root Container that stays mounted for
 *        the page lifetime (re-renders replace its children, not it).
 * @param {string} type Event type to listen for ('click', 'contextmenu', …).
 * @param {string} selector Selector matched with closest() against event.target.
 * @param {Object<string, Function>} map action value → handler(event, el, dataset).
 * @returns {Function} Detach function that removes the listener.
 */
export function delegate(root, type, selector, map) {
    if (!root || typeof root.addEventListener !== 'function') return () => {};
    const typedAttr = 'data-' + type + '-action';
    const listener = (event) => {
        const target = event.target;
        const el = target && target.closest ? target.closest(selector) : null;
        if (!el || (root.contains && !root.contains(el))) return;
        const action = el.getAttribute(typedAttr) || el.getAttribute('data-action');
        if (!action) return;
        const handler = map[action];
        if (typeof handler !== 'function') return;
        handler(event, el, el.dataset || {});
    };
    root.addEventListener(type, listener);
    return () => root.removeEventListener(type, listener);
}
