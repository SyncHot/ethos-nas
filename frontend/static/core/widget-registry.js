// EthOS NAS — Overview widget registry + per-user layout persistence
// Registry core module for configurable dashboard (issue #724).
// Widgets are rendered by overview.js; layout is stored per user in localStorage
// (key: `ethos-overview-layout-<username>`). Fallback to a sensible default.

import { getCurrentClaims } from './api.js';

// ---------------------------------------------------------------------------
// Widget definitions
// ---------------------------------------------------------------------------

const WIDGET_DEFS = {
    cpu: {
        id: 'cpu',
        title: 'CPU',
        description: 'Live CPU usage',
        defaultSize: 'sm',
        mobileSize: 'full',
        component: 'cpu'
    },
    memory: {
        id: 'memory',
        title: 'Memory',
        description: 'RAM / Swap usage',
        defaultSize: 'sm',
        mobileSize: 'full',
        component: 'memory'
    },
    disk: {
        id: 'disk',
        title: 'Disk /',
        description: 'Root filesystem usage',
        defaultSize: 'sm',
        mobileSize: 'full',
        component: 'disk'
    },
    network: {
        id: 'network',
        title: 'Network (live)',
        description: 'RX/TX rate',
        defaultSize: 'sm',
        mobileSize: 'full',
        component: 'network'
    },
    ups: {
        id: 'ups',
        title: 'UPS',
        description: 'UPS status',
        defaultSize: 'sm',
        mobileSize: 'full',
        component: 'ups',
        adminOnly: true
    },
    health: {
        id: 'health',
        title: 'Health monitor',
        description: 'System health checks',
        defaultSize: 'lg',
        mobileSize: 'full',
        component: 'health'
    }
};

// Default layout per user — order matters, each entry also carries size hint.
const DEFAULT_LAYOUT = [
    { id: 'cpu', size: 'sm' },
    { id: 'memory', size: 'sm' },
    { id: 'disk', size: 'sm' },
    { id: 'network', size: 'sm' },
    { id: 'ups', size: 'sm' },
    { id: 'health', size: 'lg' }
];

export function getWidgetDefs() {
    return WIDGET_DEFS;
}

export function getDefaultLayout() {
    return DEFAULT_LAYOUT.map(w => ({ ...w }));
}

export function getCurrentUsername() {
    const claims = getCurrentClaims();
    // JWT sub holds the username in EthOS; fallback to 'anonymous'.
    return claims?.sub || claims?.username || 'anonymous';
}

function _storageKey(username) {
    return `ethos-overview-layout-${username}`;
}

export function loadLayout() {
    const username = getCurrentUsername();
    const key = _storageKey(username);
    try {
        const raw = localStorage.getItem(key);
        if (!raw) return getDefaultLayout();
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) return getDefaultLayout();
        // Validate ids against registry
        const valid = parsed.filter(w => WIDGET_DEFS[w.id]);
        if (valid.length === 0) return getDefaultLayout();
        return valid;
    } catch (_) {
        return getDefaultLayout();
    }
}

export function saveLayout(layout) {
    const username = getCurrentUsername();
    const key = _storageKey(username);
    try {
        localStorage.setItem(key, JSON.stringify(layout));
        return true;
    } catch (_) {
        return false;
    }
}

export function addWidget(id) {
    const layout = loadLayout();
    if (!WIDGET_DEFS[id]) return layout;
    if (layout.find(w => w.id === id)) return layout; // already present
    const newLayout = [...layout, { id, size: WIDGET_DEFS[id].defaultSize || 'sm' }];
    saveLayout(newLayout);
    return newLayout;
}

export function removeWidget(id) {
    const layout = loadLayout();
    const newLayout = layout.filter(w => w.id !== id);
    saveLayout(newLayout);
    return newLayout;
}

export function moveWidget(id, direction) {
    const layout = loadLayout();
    const idx = layout.findIndex(w => w.id === id);
    if (idx === -1) return layout;
    const newIdx = direction === 'up' ? idx - 1 : idx + 1;
    if (newIdx < 0 || newIdx >= layout.length) return layout;
    const copy = [...layout];
    [copy[idx], copy[newIdx]] = [copy[newIdx], copy[idx]];
    saveLayout(copy);
    return copy;
}

export function resetLayout() {
    const username = getCurrentUsername();
    const key = _storageKey(username);
    localStorage.removeItem(key);
    return getDefaultLayout();
}

// Helper for overview.js: filter admin-only widgets
export function visibleWidgetsForCurrentUser() {
    const isAdminUser = (() => {
        try {
            const claims = getCurrentClaims();
            return claims?.role === 'admin';
        } catch { return false; }
    })();
    return Object.values(WIDGET_DEFS).filter(w => !w.adminOnly || isAdminUser);
}