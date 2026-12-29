// EthOS NAS — command palette action registry.
// Core apps and native packages can register actions that appear in the global
// command palette (Ctrl+K). Actions are persisted only in memory for the
// current session; recent usage is tracked separately in command-palette.js.
//
// Contract for an action object:
//   id: string (unique, prefix 'action:' recommended)
//   title: string
//   subtitle?: string
//   keywords?: string (free text for search)
//   icon?: string (HTML string, same format as command-palette _iconTile)
//   run: () => void
//
// Packages register via ctx.registerAction(action) (see package-windows.js).
// Core apps can import { registerAction } and call it during init.

const _actions = [];
const _seenIds = new Set();

export function registerAction(action) {
    if (!action || typeof action.id !== 'string' || !action.id) return;
    if (_seenIds.has(action.id)) {
        // Allow re-registration to update metadata; replace existing entry.
        const idx = _actions.findIndex(a => a.id === action.id);
        if (idx >= 0) {
            _actions[idx] = { ..._actions[idx], ...action };
        }
        return;
    }
    _seenIds.add(action.id);
    // Normalize fields.
    const normalized = {
        id: action.id,
        title: String(action.title || action.id),
        subtitle: String(action.subtitle || ''),
        keywords: String(action.keywords || action.title || ''),
        icon: action.icon || '',
        run: typeof action.run === 'function' ? action.run : () => {},
    };
    _actions.push(normalized);
}

export function getActions() {
    // Return a shallow copy to prevent external mutation.
    return _actions.slice();
}

export function clearActions() {
    _actions.length = 0;
    _seenIds.clear();
}

// Optional: recent usage tracking is handled in command-palette.js to keep
// this module purely declarative.