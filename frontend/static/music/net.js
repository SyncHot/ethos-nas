// EthOS Music PWA — NAS reachability probes, the status banner and theme handling.
// Split 1:1 out of music.js; behaviour is unchanged.

import { getToken } from '../core/api.js';
import * as offline from './offline.js';
import { els, esc, toast } from './dom.js';
import { renderView } from './nav.js';
import { refreshLibrary, ui } from './state.js';

export const THEME_KEY = 'ethos.music.theme';

export const NET_PROBE_MS = 30000;

export const NET_RETRY_MS = 5000;

export let _probeTimer = null;

export function netLabel() {
    if (ui.net === 'offline') return 'Offline';
    if (ui.net === 'nas-down') return 'NAS unreachable';
    return 'Online';
}

export function renderBanner() {
    const el = els.banner;
    if (!el) return;
    if (ui.net === 'online') { el.hidden = true; el.innerHTML = ''; return; }
    const text = ui.net === 'offline'
        ? 'No network — you are playing what is on the phone.'
        : 'The NAS is not responding — new tracks and playlists are temporarily unavailable.';
    el.dataset.kind = ui.net;
    el.innerHTML = `
        <span class="mu-banner-text">${esc(text)}</span>
        <button type="button" data-act="probe-net">Try again</button>
        <button type="button" data-act="open-downloads">Downloads</button>`;
    el.hidden = false;
}

export function setNetState(state) {
    ui.net = state;
    if (els.net) {
        els.net.hidden = state === 'online';
        els.net.textContent = netLabel();
        els.net.dataset.kind = state === 'online' ? '' : state;
    }
    renderBanner();
    scheduleProbe(state === 'online' ? NET_PROBE_MS : NET_RETRY_MS);
}

export function scheduleProbe(delay) {
    clearTimeout(_probeTimer);
    // A hidden tab does not poll: the visibility listener probes on return.
    if (document.visibilityState === 'hidden') return;
    _probeTimer = setTimeout(() => { probeNet().catch(() => {}); }, delay);
}

export async function probeNet() {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        setNetState('offline');
        return ui.net;
    }
    let reachable = false;
    try {
        const token = getToken();
        const res = await fetch('/api/system/status', {
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            cache: 'no-store',
        });
        reachable = res.status < 500;
    } catch { reachable = false; }
    setNetState(reachable ? 'online' : 'nas-down');
    if (reachable && !ui.localOnly) {
        // Server is back: pull the library and retry whatever was waiting.
        offline.resumeServerErrors();
        refreshLibrary().catch(() => {});
    }
    return ui.net;
}

export function noteNetworkError() {
    ui.errors.push({ at: Date.now(), net: navigator.onLine === false ? 'offline' : 'nas-down' });
    if (ui.errors.length > 10) ui.errors.shift();
    if (ui.net === 'offline') return;
    if (ui.net !== 'nas-down') setNetState(navigator.onLine === false ? 'offline' : 'nas-down');
    else scheduleProbe(NET_RETRY_MS);
}

export function themePref() {
    try {
        const value = localStorage.getItem(THEME_KEY);
        return ['dark', 'light', 'auto'].includes(value) ? value : 'dark';
    } catch { return 'dark'; }
}

export function resolvedTheme(pref = themePref()) {
    if (pref !== 'auto') return pref;
    try { return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'; }
    catch { return 'dark'; }
}

export function applyTheme(pref = themePref()) {
    const resolved = resolvedTheme(pref);
    document.documentElement.className = resolved;
    // The shared key stays light/dark so the desktop shell never sees "auto".
    try { localStorage.setItem('ethos-theme', resolved); } catch { /* private mode */ }
    const label = document.querySelector('#mu-menu [data-action="theme"]');
    if (label) {
        label.textContent = pref === 'auto' ? 'Theme: automatic'
            : pref === 'light' ? 'Theme: light' : 'Theme: dark';
    }
}

export function cycleTheme() {
    const order = ['dark', 'light', 'auto'];
    const next = order[(order.indexOf(themePref()) + 1) % order.length];
    try { localStorage.setItem(THEME_KEY, next); } catch { /* private mode */ }
    applyTheme(next);
    toast(next === 'auto' ? 'Theme: automatic (system)' : next === 'light' ? 'Theme: light' : 'Theme: dark');
}

export function setNet(offlineMode) {
    setNetState(offlineMode ? 'offline' : 'online');
}

export function toggleTheme() {
    cycleTheme();
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "probe-net": async (_target, _act, _key) => {
        const state = await probeNet();
        if (ui.view !== 'login') renderView();
        toast(state === 'online' ? 'NAS responding' : 'NAS still not responding', state === 'online' ? 'info' : 'warning');
        return;
    
    },
    "toggle-theme": async (_target, _act, _key) => { toggleTheme(); return; 
    },
};
