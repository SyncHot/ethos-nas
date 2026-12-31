// EthOS Terminal — standalone PWA at /terminal (issue #4, docs/terminal-pwa.md).
//
// Installable phone/desktop client for the browser terminal: multi-tab xterm
// sessions over `WS /ws/terminal/{target}` (same backend and wire protocol as
// the desktop window), tmux persistence via a per-tab sid, a no-prompt shell
// default (new tabs open straight into the `host` shell so commands — e.g.
// `ssh user@host` — work immediately; #750, with the terminal-native `login` /
// `user:<name>` flow kept behind the `?target=` escape hatch), live
// zsh-style suggestions, and notifications when something finishes — a long
// command completing (OSC marker from the injected PROMPT_COMMAND, parsed by
// ./completion.js) or the session ending (shell exit / agent CLI done).
//
// Admin-only by construction: every terminal target bypasses path_scope, so
// the backend answers 403/close-4003 for non-admins and this page shows an
// explanatory card instead of a dead terminal.

import { getToken, setToken, getCurrentClaims, apiJsonFetch, apiRequest } from '../core/api.js';
import { connectWs } from '../core/ws.js';
import { notify, desktopNotify, requestNotificationPermission } from '../core/notification-center.js';
import { log } from '../core/logger.js';
import '../core/error-reporter.js';
import { createCompletionWatcher } from './completion.js';
import {
    createInputTracker, inputBytesFor, lineAfterSuggestion,
} from './suggest.js';
import { createOsc52Tap } from '../core/osc52-clipboard.js';
import { attachImagePaste, pasteImageFiles } from '../core/terminal-paste-image.js';

const TABS_KEY = 'ethos-terminal-pwa-tabs';
const ALERTS_KEY = 'ethos-terminal-pwa-alerts';
const REPEAT_KEY = 'ethos-terminal-pwa-repeat';   // #598 — hold repeat speed (slow/normal/fast)
const HAPTICS_KEY = 'ethos-terminal-pwa-haptics'; // #598 — vibration tick on modifier taps (on/off)
const DOUBLE_TAP_KEY = 'ethos-terminal-pwa-double-tap'; // #736 — double-tap window ms
const KEYBAR_LAYOUT_KEY = 'ethos-terminal-pwa-keybar-layout'; // #597 — group order/visibility (client-side only)
const DENSITY_KEY = 'ethos-terminal-pwa-density'; // #745 — compact/comfortable density toggle
const VALID_SID = /^[A-Za-z0-9_-]{8,64}$/;
// Alerts thresholds offered in the menu; "off" disables command-finished alerts.
const ALERT_OPTIONS = [
    { value: 'off', label: 'Alerts off', ms: Infinity },
    { value: '10000', label: 'After 10 s', ms: 10_000 },
    { value: '30000', label: 'After 30 s', ms: 30_000 },
    { value: '120000', label: 'After 2 min', ms: 120_000 },
];
// #598 — hold-repeat speeds (Termius-style three degrees). "normal" is the
// historic default (450/90 ms); the menu select persists the choice.
const REPEAT_OPTIONS = [
    { value: 'slow', label: 'Slow' },
    { value: 'normal', label: 'Normal' },
    { value: 'fast', label: 'Fast' },
];
const HAPTICS_OPTIONS = [
    { value: 'off', label: 'Off' },
    { value: 'on', label: 'On' },
];
// #736 — double-tap window for background Tab gesture
const DOUBLE_TAP_OPTIONS = [
    { value: '250', label: '250 ms', ms: 250 },
    { value: '350', label: '350 ms', ms: 350 },
    { value: '500', label: '500 ms', ms: 500 },
];
const $ = (id) => document.getElementById(id);
const els = {
    login: $('term-login'),
    admin: $('term-admin'),
    main: $('term-main'),
    loginForm: $('term-login-form'),
    loginError: $('term-login-error'),
    pill: $('term-pill'),
    menuBtn: $('term-menu-btn'),
    menu: $('term-menu'),
    install: $('term-install'),
    notif: $('term-notif'),
    pasteImage: $('term-paste-image'),
    alerts: $('term-alerts'),
    repeat: $('term-repeat'),
    haptics: $('term-haptics'),
    doubleTap: $('term-double-tap'),
    density: $('term-density'),
    theme: $('term-theme'),
    desktop: $('term-desktop-link'),
    logout: $('term-logout'),
    tabs: $('term-tab-list'),
    tabAdd: $('term-tab-add'),
    suggest: $('term-suggest'),
    panes: $('term-panes'),
    keybar: $('term-keybar'),
    keybarEdit: $('term-keybar-edit'),
    keybarRows: $('term-kb-edit-rows'),
    keybarReset: $('term-kb-reset'),
    keybarDone: $('term-kb-done'),
    keybarCustomize: $('term-keybar-customize'),
};

const state = {
    options: null,          // /api/terminal/options payload (admin gate)
    tabs: [],               // tab objects in tab-bar order
    activeId: null,
    installPrompt: null,
    offline: !navigator.onLine,
};

function toast(message, kind = 'info') {
    try { notify({ kind, title: 'Terminal', message }); } catch { /* toast host missing */ }
}

function errorText(error) {
    if (error?.status === 401) return 'Your session expired — sign in again.';
    return error?.detail || error?.message || 'Request failed';
}

// ── auth ─────────────────────────────────────────────────────────────────────

function claims() {
    return getCurrentClaims() || null;
}

function authed() {
    const token = getToken();
    if (!token) return false;
    const payload = claims();
    if (!payload) return false;
    if (payload.exp && payload.exp * 1000 <= Date.now() + 5000) {
        try { localStorage.removeItem('token'); } catch { /* ignore */ }
        fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
        return false;
    }
    return true;
}

function showLogin() {
    els.login.hidden = false;
    els.main.hidden = true;
    els.admin.hidden = true;
    els.loginError.textContent = '';
    setTimeout(() => els.loginForm?.querySelector('input[name="username"]')?.focus(), 50);
}

function showAdminCard() {
    els.login.hidden = true;
    els.main.hidden = true;
    els.admin.hidden = false;
}

function showMain() {
    els.login.hidden = true;
    els.admin.hidden = true;
    els.main.hidden = false;
}

// ── status pill ──────────────────────────────────────────────────────────────

const PILL_CLASS = {
    connecting: 'is-warn', connected: 'is-ok', reconnecting: 'is-warn',
    error: 'is-bad', disconnected: '', offline: 'is-bad',
};

function renderPill() {
    const tab = activeTab();
    const status = tab ? tab.status : { kind: 'disconnected', text: 'no tab' };
    els.pill.className = `term-pill ${PILL_CLASS[status.kind] || ''}`.trim();
    els.pill.textContent = status.text;
}

function setTabStatus(tab, kind, text) {
    tab.status = { kind, text };
    if (tab.id === state.activeId) renderPill();
}

// ── tabs (multi-session, persisted so reloads re-attach tmux) ────────────────

function newSid() {
    try {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
    } catch { /* insecure context — fall through */ }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
        const r = (Math.random() * 16) | 0;
        return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
    });
}

function loginFromTarget(target) {
    const value = String(target || '');
    if (value.startsWith('user:')) return value.slice(5);
    if (value === 'login') return 'shell';
    return value || 'shell';
}

function activeTab() {
    return state.tabs.find((tab) => tab.id === state.activeId) || null;
}

function alertThresholdMs() {
    const stored = localStorage.getItem(ALERTS_KEY) || '30000';
    const option = ALERT_OPTIONS.find((o) => o.value === stored);
    return option ? option.ms : 30_000;
}

function makeTab({ login, target, sid }) {
    const resolvedSid = VALID_SID.test(sid || '') ? sid : newSid();
    const resolvedTarget = target || 'login';
    return {
        id: resolvedSid,
        sid: resolvedSid,
        target: resolvedTarget,
        login: login || loginFromTarget(resolvedTarget),
        term: null,
        fitAddon: null,
        watcher: null,
        osc52Tap: null,
        pane: null,
        ws: null,
        connected: false,
        intentionalClose: false,
        ownCloseMsg: false,
        wasConnected: false,
        endNotified: false,
        tracker: createInputTracker(),
        suggestions: [],
        suggestSeq: 0,
        suggestTimer: null,
        status: { kind: 'connecting', text: 'connecting…' },
    };
}

function persistTabs() {
    try {
        localStorage.setItem(TABS_KEY, JSON.stringify({
            active: state.activeId,
            tabs: state.tabs.map((tab) => ({
                sid: tab.sid, target: tab.target, login: tab.login,
            })),
        }));
    } catch { /* storage unavailable — tabs still work for this page load */ }
}

function loadSavedTabs() {
    try {
        const raw = JSON.parse(localStorage.getItem(TABS_KEY) || 'null');
        if (!raw || !Array.isArray(raw.tabs)) return null;
        const tabs = raw.tabs
            .filter((tab) => tab && VALID_SID.test(tab.sid || '') && typeof tab.target === 'string' && tab.target)
            .map((tab) => ({ sid: tab.sid, target: tab.target, login: tab.login || loginFromTarget(tab.target) }));
        if (!tabs.length) return null;
        const active = tabs.some((tab) => tab.sid === raw.active) ? raw.active : tabs[0].sid;
        return { tabs, active };
    } catch {
        return null;
    }
}

function renderTabs() {
    els.tabs.innerHTML = '';
    for (const tab of state.tabs) {
        const node = document.createElement('div');
        node.className = `term-tab${tab.id === state.activeId ? ' is-active' : ''}`;
        node.setAttribute('role', 'tab');
        node.setAttribute('aria-selected', String(tab.id === state.activeId));
        node.dataset.tabId = tab.id;
        const label = document.createElement('span');
        label.className = 'term-tab-label';
        label.textContent = tab.login || 'shell';
        node.append(label);
        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'term-tab-close';
        close.title = 'Close tab';
        close.setAttribute('aria-label', `Close tab ${tab.login || ''}`.trim());
        close.textContent = '×';
        close.addEventListener('click', (event) => {
            event.stopPropagation();
            closeTab(tab.id);
        });
        node.append(close);
        node.addEventListener('click', () => activateTab(tab.id));
        els.tabs.append(node);
    }
}

function activateTab(id) {
    const tab = state.tabs.find((item) => item.id === id);
    if (!tab) return;
    disarmKeyModifiers(); // a modifier armed for one session must not leak into another
    setFnPage(false);     // #598 — the F-key page is per-session too; never leak across tabs
    // #735 — a held keybar key belongs to the session you were holding on: stop
    // the repeat stream (same path as window blur) so it cannot follow into the
    // newly activated tab.
    for (const stop of keybarRepeatStoppers) stop();
    state.activeId = id;
    for (const item of state.tabs) {
        if (item.pane) item.pane.hidden = item.id !== id;
    }
    hideSuggestions();
    renderTabs();
    persistTabs();
    ensureTabTerm(tab);
    if (!tab.ws && !tab.intentionalClose) connectTab(tab);
    try { tab.fitAddon?.fit(); } catch { /* not laid out yet */ }
    sendResize(tab);
    renderPill();
    tab.term?.focus();
}

function closeTab(id) {
    const index = state.tabs.findIndex((tab) => tab.id === id);
    if (index < 0) return;
    const tab = state.tabs[index];
    tab.intentionalClose = true;
    clearTabSuggestions(tab);
    if (tab.ws) {
        try { tab.ws.close(); } catch { /* already closed */ }
        tab.ws = null;
    }
    if (tab.term) {
        try { tab.term.dispose(); } catch { /* already disposed */ }
        tab.term = null;
    }
    tab.pane?.remove();
    state.tabs.splice(index, 1);
    hideSuggestions();
    if (state.activeId === id) {
        state.activeId = null;
        const next = state.tabs[Math.min(index, state.tabs.length - 1)];
        if (next) {
            activateTab(next.id);
            return;
        }
        // No tabs left — a terminal always has at least one shell tab.
        openNewTab();
        return;
    }
    persistTabs();
    renderTabs();
}

function openNewTab() {
    // #750 — new tabs open straight into a shell: the `host` target runs bash
    // as the service account with no login/password prompt, so commands (e.g.
    // `ssh user@host`) work immediately. The terminal-native Linux login is no
    // longer the default; it stays reachable through the `?target=login` /
    // `?target=user:<name>` escape hatch (see startMain).
    const tab = makeTab({ target: 'host' });
    state.tabs.push(tab);
    activateTab(tab.id);
}

// ── xterm + WebSocket session (one per tab) ──────────────────────────────────

const decoder = new TextDecoder();
const encoder = new TextEncoder();

// #740 — strip tmux alternate-screen / application-cursor sequences to keep
// xterm.js in the normal buffer (scrollback enabled) and prevent wheel → arrow
// conversion that triggers bash history recall on touch devices.
const ALT_SCREEN_RE = /\x1b\[\?1049[hl]/g;
const APP_CURSOR_RE = /\x1b\[\?1h|\x1b=/g;
function filterTmuxControl(str) {
    return str.replace(ALT_SCREEN_RE, '').replace(APP_CURSOR_RE, '');
}

function termTheme() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name) => cs.getPropertyValue(name).trim();
    return {
        background: v('--surface-0') || '#111827',
        foreground: v('--text-1') || '#e2e8f0',
        cursor: v('--accent') || '#3584e4',
        selectionBackground: 'rgba(60, 110, 245, 0.30)',
    };
}

function createWatcher(tab) {
    return createCompletionWatcher({
        thresholdMs: alertThresholdMs(),
        onDone: ({ exitCode, elapsedMs }) => {
            const seconds = Math.round(elapsedMs / 1000);
            const when = seconds >= 90 ? `${Math.round(seconds / 60)} min` : `${seconds} s`;
            const message = `Command finished after ${when} (exit ${exitCode})`;
            toast(message, exitCode === 0 ? 'success' : 'warning');
            desktopNotify({
                title: 'EthOS Terminal — command finished',
                message,
                tag: `ethos-terminal-done-${tab.sid}`,
            });
        },
    });
}

function ensureTabTerm(tab) {
    if (tab.term || typeof window.Terminal === 'undefined') return tab.term;
    const pane = document.createElement('div');
    pane.className = 'term-host term-pane';
    pane.dataset.sid = tab.sid;
    pane.hidden = tab.id !== state.activeId;
    els.panes.append(pane);
    tab.pane = pane;

    const term = new window.Terminal({
        cursorBlink: true,
        fontSize: 13,
        fontFamily: "'JetBrains Mono','Fira Code',Consolas,'Courier New',monospace",
        scrollback: 3000,
        theme: termTheme(),
    });
    const fitAddon = new window.FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(pane);
    tab.term = term;
    tab.fitAddon = fitAddon;
    tab.watcher = createWatcher(tab);
    // OSC 52 tap: pi and friends copy terminal selections by writing
    // `ESC ] 52;c;<base64>` — xterm.js ignores it, so we decode it here and put
    // the text into the browser clipboard (core/osc52-clipboard.js).
    tab.osc52Tap = createOsc52Tap();

    // Let the browser handle Ctrl/Cmd+V (paste) and Ctrl/Cmd+C with a selection
    // (copy) — same reasoning as the desktop app (apps/terminal.js).
    term.attachCustomKeyEventHandler((ev) => {
        if (ev.type === 'keydown' && ev.key.toLowerCase() === 'v' && (ev.ctrlKey || ev.metaKey) && !ev.altKey) {
            return false;
        }
        if (ev.type === 'keydown' && ev.key.toLowerCase() === 'c'
            && (ev.ctrlKey || ev.metaKey) && !ev.altKey && term.hasSelection()) {
            return false;
        }
        return true;
    });
    term.onData((raw) => {
        // Sticky Ctrl/Alt from the mobile key bar: remap before sending so the
        // PTY sees exactly what a hardware keyboard would produce.
        const data = consumeKeyModifier(raw);
        if (tab.ws && tab.ws.readyState === WebSocket.OPEN) {
            tab.ws.send(encoder.encode(data));
        }
        if (data.includes('\r') || data.includes('\n')) {
            tab.watcher.noteEnter();
        }
        noteTypedInput(tab, data);
    });
    // Clipboard image paste + drag & drop (parity with the desktop app).
    attachImagePaste(pane, {
        getTarget: () => tab.target,
        getSid: () => tab.sid,
        insert: (text) => {
            if (tab.term) {
                tab.term.focus();
                tab.term.paste(text);
            }
        },
    });
    pane.addEventListener('pointerdown', () => term.focus());

    const ro = new ResizeObserver(() => {
        if (tab.id !== state.activeId || !tab.fitAddon) return;
        try {
            tab.fitAddon.fit();
            sendResize(tab);
        } catch { /* hidden — refit on next resize */ }
    });
    ro.observe(pane);
    return term;
}

function sendResize(tab) {
    if (!tab || !tab.ws || tab.ws.readyState !== WebSocket.OPEN || !tab.term) return;
    const cols = tab.term.cols, rows = tab.term.rows;
    if (!cols || !rows) return;
    try { tab.ws.send(JSON.stringify({ type: 'resize', cols, rows })); } catch { /* ignore */ }
}

function connectTab(tab) {
    const term = ensureTabTerm(tab);
    if (!term) {
        setTabStatus(tab, 'error', 'xterm.js failed to load — reload the page');
        return;
    }
    if (tab.ws) {
        tab.intentionalClose = true;
        try { tab.ws.close(); } catch { /* ignore */ }
        tab.ws = null;
    }
    tab.intentionalClose = false;
    tab.ownCloseMsg = false;
    tab.wasConnected = false;
    tab.endNotified = false;
    tab.watcher.reset();
    tab.osc52Tap.reset();
    tab.tracker.reset();
    clearTabSuggestions(tab, { hideStrip: tab.id === state.activeId });
    if (tab.id === state.activeId) {
        try { tab.fitAddon.fit(); } catch { /* ignore */ }
    }
    term.write(`\x1b[90mConnecting to ${tab.login}…\x1b[0m\r\n`);
    setTabStatus(tab, 'connecting', `connecting → ${tab.login}`);

    tab.ws = connectWs(
        `/ws/terminal/${encodeURIComponent(tab.target)}?sid=${tab.sid}`,
        (data) => {
            if (!tab.term) return;
            let text;
            if (typeof data === 'string') {
                text = filterTmuxControl(data);
            } else if (data instanceof ArrayBuffer) {
                const bytes = new Uint8Array(data);
                text = decoder.decode(bytes, { stream: true });
                text = filterTmuxControl(text);
            } else {
                return;
            }
            tab.term.write(text);
            tab.watcher.feed(text);
            tab.osc52Tap.feed(text);
        },
        {
            appId: 'terminal-pwa',
            isJson: false,
            name: `terminal-pwa:${tab.login}`,
            stopOnCodes: [1000, 4002, 4003, 4004],
            heartbeatMs: 30_000,
            onOpen: (ws) => {
                ws.binaryType = 'arraybuffer';
                tab.wasConnected = true;
                setTabStatus(tab, 'connected', tab.login);
                sendResize(tab);
                if (tab.id === state.activeId) tab.term?.focus();
            },
            onClose: (ev) => {
                if (tab.intentionalClose) return;
                tab.ownCloseMsg = true;
                const code = ev && ev.code;
                if (code === 1000) {
                    setTabStatus(tab, 'disconnected', 'shell exited');
                    // "pi ended a task" / command chain done: the session itself
                    // ended. Notify once per connection generation, but only when
                    // the session had actually run something.
                    if (tab.wasConnected && !tab.endNotified) {
                        tab.endNotified = true;
                        const message = `Session on ${tab.login} ended — shell exited.`;
                        toast(message, 'info');
                        desktopNotify({
                            title: 'EthOS Terminal — session ended',
                            message,
                            tag: `ethos-terminal-end-${tab.sid}`,
                        });
                    }
                    return;
                }
                if (code === 4001) { setTabStatus(tab, 'error', 'authentication failed — reload the page'); return; }
                if (code === 4002) { setTabStatus(tab, 'error', 'login rejected'); return; }
                if (code === 4003) { showAdminCard(); return; }
                if (code === 4004) { setTabStatus(tab, 'error', 'invalid working directory'); return; }
            },
            onReconnectScheduled: (delay) => {
                setTabStatus(tab, 'reconnecting', `disconnected — retrying in ${Math.ceil(delay / 1000)}s`);
            },
            onAuthFailure: () => {
                // ws.js treats 4003 as an auth close; codes this page messages
                // itself are suppressed via ownCloseMsg (same as the desktop app).
                if (!tab.ownCloseMsg) setTabStatus(tab, 'error', 'authentication failed — reload the page');
            },
        },
    );
}

// ── suggestions (zsh-style completions, docs/terminal-pwa.md) ────────────────
// ./suggest.js owns the pure input-line model; this section debounces the
// POST /api/terminal/complete calls for the active tab, renders the chip strip
// and accepts a chip by sending the right backspaces/Ctrl+U + text to the PTY.

const SUGGEST_DEBOUNCE_MS = 120;
const SUGGEST_MAX_CHIPS = 12;

function recordHistory(command) {
    apiRequest('/api/terminal/history', { method: 'POST', body: { command } }).catch((error) => {
        log('warn', 'terminal-pwa', 'history record failed', { detail: errorText(error) });
    });
}

function noteTypedInput(tab, data) {
    if (!tab.tracker) return;
    const event = tab.tracker.feed(data);
    if (event.submitted !== null) {
        clearTabSuggestions(tab, { hideStrip: tab.id === state.activeId });
        if (tab.id === state.activeId) hideSuggestions();
        const command = event.submitted.trim();
        if (command) recordHistory(command);
        return;
    }
    if (event.dirty || !event.line.trim()) {
        clearTabSuggestions(tab, { hideStrip: tab.id === state.activeId });
        return;
    }
    scheduleSuggestions(tab);
}

function scheduleSuggestions(tab) {
    if (tab.suggestTimer) clearTimeout(tab.suggestTimer);
    const line = tab.tracker ? tab.tracker.line : '';
    if (!line.trim()) {
        clearTabSuggestions(tab, { hideStrip: tab.id === state.activeId });
        return;
    }
    tab.suggestTimer = setTimeout(() => {
        tab.suggestTimer = null;
        fetchSuggestions(tab, line).catch(() => { /* logged inside */ });
    }, SUGGEST_DEBOUNCE_MS);
}

async function fetchSuggestions(tab, line) {
    const seq = ++tab.suggestSeq;
    try {
        const payload = await apiRequest('/api/terminal/complete', {
            method: 'POST',
            body: { target: tab.target, sid: tab.sid, line, cursor: line.length },
        });
        // A newer keystroke invalidated this response — drop it.
        if (seq !== tab.suggestSeq || !tab.tracker || tab.tracker.line !== line) return;
        tab.suggestions = Array.isArray(payload?.suggestions) ? payload.suggestions : [];
        if (tab.id === state.activeId) renderSuggestions(tab);
    } catch (error) {
        if (seq === tab.suggestSeq) {
            log('debug', 'terminal-pwa', 'completion request failed', { detail: errorText(error) });
        }
    }
}

function clearTabSuggestions(tab, { hideStrip = false } = {}) {
    tab.suggestSeq += 1;
    tab.suggestions = [];
    if (tab.suggestTimer) {
        clearTimeout(tab.suggestTimer);
        tab.suggestTimer = null;
    }
    if (hideStrip) hideSuggestions();
}

function renderSuggestions(tab) {
    const items = tab.suggestions || [];
    if (tab.id !== state.activeId || !items.length) {
        hideSuggestions();
        return;
    }
    els.suggest.innerHTML = '';
    for (const item of items.slice(0, SUGGEST_MAX_CHIPS)) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'term-suggest-chip';
        chip.setAttribute('role', 'option');
        chip.dataset.kind = item.kind || '';
        const kind = document.createElement('span');
        kind.className = 'term-suggest-kind';
        kind.textContent = item.kind || '';
        chip.append(kind);
        const label = document.createElement('span');
        label.textContent = item.label || item.value || '';
        chip.append(label);
        chip.addEventListener('click', (event) => {
            event.preventDefault();
            acceptSuggestion(tab, item);
        });
        els.suggest.append(chip);
    }
    els.suggest.hidden = false;
}

function acceptSuggestion(tab, item) {
    if (!item || typeof item.value !== 'string' || !tab.tracker) return;
    const line = tab.tracker.line;
    const bytes = inputBytesFor(item, line);
    if (!bytes) return;
    tab.tracker.setLine(lineAfterSuggestion(line, item));
    clearTabSuggestions(tab, { hideStrip: true });
    if (tab.ws && tab.ws.readyState === WebSocket.OPEN) {
        tab.ws.send(encoder.encode(bytes));
    }
    tab.term?.focus();
    // Accepting a directory invites the next completion (its contents).
    if (item.kind === 'dir' || String(item.value).endsWith('/')) {
        scheduleSuggestions(tab);
    }
}

function hideSuggestions() {
    els.suggest.hidden = true;
    els.suggest.innerHTML = '';
}

// ── install / theme / menu ───────────────────────────────────────────────────

function isStandalone() {
    return window.matchMedia?.('(display-mode: standalone)').matches || navigator.standalone === true;
}

function updateInstallButton() {
    if (els.install) els.install.hidden = isStandalone();
}

async function installApp() {
    if (state.installPrompt) {
        state.installPrompt.prompt();
        const choice = await state.installPrompt.userChoice.catch(() => ({ outcome: 'dismissed' }));
        if (choice.outcome === 'accepted') {
            state.installPrompt = null;
            updateInstallButton();
        }
        return;
    }
    toast('Use the browser menu → “Add to Home screen” / “Install”.', 'info');
}

function toggleTheme() {
    const dark = document.documentElement.classList.contains('dark');
    document.documentElement.className = dark ? 'light' : 'dark';
    try { localStorage.setItem('ethos-theme', dark ? 'light' : 'dark'); } catch { /* ignore */ }
}

// #745 — density toggle (compact/comfortable)
function applyDensity() {
    const stored = localStorage.getItem(DENSITY_KEY);
    const comfortable = stored === 'comfortable';
    if (comfortable) {
        document.documentElement.classList.add('term-comfortable');
    } else {
        document.documentElement.classList.remove('term-comfortable');
    }
    if (els.density) {
        els.density.textContent = comfortable ? 'Compact size' : 'Comfortable size';
        els.density.setAttribute('aria-pressed', String(comfortable));
    }
}

function toggleDensity() {
    const stored = localStorage.getItem(DENSITY_KEY);
    const next = stored === 'comfortable' ? 'compact' : 'comfortable';
    try { localStorage.setItem(DENSITY_KEY, next); } catch { /* ignore */ }
    applyDensity();
    toggleMenu(false);
}

function toggleMenu(force) {
    const open = force === undefined ? els.menu.hidden : force;
    els.menu.hidden = !open;
    els.menuBtn.setAttribute('aria-expanded', String(open));
    updateInstallButton();
}

/**
 * "Paste image" menu button — phones have no Ctrl+V: the system paste menu
 * does not always deliver an image through a `paste` event, so read the
 * clipboard explicitly (navigator.clipboard.read(); needs a user gesture and
 * a secure context). Upload + insert go through the shared core helper.
 */
async function pasteImageFromClipboard() {
    toggleMenu(false);
    const tab = activeTab();
    try {
        if (!navigator.clipboard || !navigator.clipboard.read) {
            throw new Error('this browser cannot read the clipboard — copy the image, then paste into the terminal');
        }
        const items = await navigator.clipboard.read();
        const files = [];
        for (const item of items) {
            const type = item.types.find((t) => t.startsWith('image/'));
            if (!type) continue;
            const blob = await item.getType(type);
            const ext = (type.split('/')[1] || 'png').split(';')[0];
            files.push(new File([blob], `pasted-image.${ext}`, { type }));
        }
        if (!files.length) {
            toast('No image in the clipboard — copy an image first', 'info');
            return;
        }
        await pasteImageFiles(files, {
            target: tab ? tab.target : 'host',
            sid: (tab && tab.sid) || '',
            insert: (text) => {
                if (tab && tab.term) {
                    tab.term.focus();
                    tab.term.paste(text);
                }
            },
        });
    } catch (err) {
        const detail = err?.detail || err?.message || 'Clipboard read failed';
        log('error', `Terminal image paste (clipboard.read) failed: ${detail}`, '', { source: 'browser:terminal-pwa' });
        toast(`Image paste failed: ${detail}`, 'error');
    }
}

async function enableNotifications() {
    const permission = await requestNotificationPermission();
    if (permission === 'granted') {
        toast('Notifications enabled — you will be alerted when a command or session finishes.', 'success');
    } else {
        toast('Notification permission was not granted.', 'warning');
    }
}

// ── events ───────────────────────────────────────────────────────────────────

function bindEvents() {
    els.loginForm.addEventListener('submit', async (event) => {
        event.preventDefault();
        els.loginError.textContent = '';
        const data = new FormData(els.loginForm);
        const usernameValue = String(data.get('username') || '').trim();
        const password = String(data.get('password') || '');
        if (!usernameValue || !password) {
            els.loginError.textContent = 'Username and password are required.';
            return;
        }
        const button = els.loginForm.querySelector('button[type="submit"]');
        button.disabled = true;
        try {
            const response = await fetch('/api/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username: usernameValue, password }),
            });
            const payload = await response.json().catch(() => ({}));
            if (!response.ok || !payload.token) {
                els.loginError.textContent = payload.detail || 'Sign in failed.';
                return;
            }
            setToken(payload.token);
            localStorage.setItem('token', payload.token);
            localStorage.setItem('user', JSON.stringify(payload.user || {}));
            await startMain();
        } catch {
            els.loginError.textContent = 'The NAS is unreachable.';
        } finally {
            button.disabled = false;
        }
    });

    els.tabAdd.addEventListener('click', () => openNewTab());

    els.menuBtn.addEventListener('click', () => toggleMenu());
    els.pasteImage?.addEventListener('click', pasteImageFromClipboard);
    document.addEventListener('pointerdown', (event) => {
        if (!els.menu.hidden && !els.menu.contains(event.target) && event.target !== els.menuBtn) {
            toggleMenu(false);
        }
    });
    els.install?.addEventListener('click', installApp);
    els.notif?.addEventListener('click', enableNotifications);
    els.theme?.addEventListener('click', toggleTheme);
    els.density?.addEventListener('click', toggleDensity);
    els.logout?.addEventListener('click', () => {
        try {
            localStorage.removeItem('token');
            localStorage.removeItem('user');
            // Do not leave tmux sessions of the signed-out account restorable.
            localStorage.removeItem(TABS_KEY);
        } catch { /* ignore */ }
        fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
        window.location.reload();
    });

    els.alerts.addEventListener('change', () => {
        try { localStorage.setItem(ALERTS_KEY, els.alerts.value); } catch { /* ignore */ }
        for (const tab of state.tabs) tab.watcher?.setThreshold(alertThresholdMs());
    });

    // #598 — repeat speed + haptics persist; both are read live at tap/press time.
    els.repeat.addEventListener('change', () => {
        try { localStorage.setItem(REPEAT_KEY, els.repeat.value); } catch { /* ignore */ }
    });
    els.haptics.addEventListener('change', () => {
        try { localStorage.setItem(HAPTICS_KEY, els.haptics.value); } catch { /* ignore */ }
    });
    // #736 — double-tap window persist
    els.doubleTap.addEventListener('change', () => {
        try { localStorage.setItem(DOUBLE_TAP_KEY, els.doubleTap.value); } catch { /* ignore */ }
    });

    window.addEventListener('offline', () => {
        state.offline = true;
        const tab = activeTab();
        if (tab) setTabStatus(tab, 'offline', 'offline — the terminal needs the NAS');
    });
    window.addEventListener('online', () => {
        state.offline = false;
        const tab = activeTab();
        if (!tab) return;
        const open = tab.ws && tab.ws.readyState === WebSocket.OPEN;
        setTabStatus(tab, open ? 'connected' : 'disconnected', open ? tab.login : 'disconnected');
    });

    window.addEventListener('beforeinstallprompt', (event) => {
        event.preventDefault();
        state.installPrompt = event;
        updateInstallButton();
    });

    // Closing the page must not leave PTYs orphaned when tmux is absent.
    window.addEventListener('pagehide', () => {
        for (const tab of state.tabs) {
            tab.intentionalClose = true;
            try { tab.ws?.close(); } catch { /* ignore */ }
        }
    });

    // Theme follows the page (light/dark toggle in the menu).
    new MutationObserver(() => {
        for (const tab of state.tabs) {
            if (tab.term) tab.term.options.theme = termTheme();
        }
    }).observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
}

// ── mobile key bar (Termius-style groups above the keyboard: modifiers+basics,
// arrows, navigation, special characters #596) ──
//
// Sticky modifiers + long-press repeat, modelled on Termius' "keyboard add-on"
// (docs.termius.com/terminal/mobile-terminal): Ctrl/Alt latch when tapped and
// are consumed by the next key — a letter typed on the soft keyboard becomes
// its control character (Ctrl+C → \x03) or an ESC-prefixed meta key (Alt+b →
// \x1bb), and bar arrows gain the Ctrl modifier (Ctrl+←/→ = word motion).
// Arrows marked data-repeat also auto-repeat while held, like Termius'
// "holding longer produces a continuous series of keystrokes".

// #598 — hold-repeat speeds. The value is read at pointerdown time (not baked
// into the closure), so changing the menu setting applies live on the next hold.
const REPEAT_SPEEDS = {
    slow: { delay: 700, interval: 150 },
    normal: { delay: 450, interval: 90 },  // default — historic constants
    fast: { delay: 280, interval: 50 },
};

function repeatSpeed() {
    let stored = 'normal';
    try { stored = localStorage.getItem(REPEAT_KEY) || 'normal'; } catch { /* ignore */ }
    return REPEAT_SPEEDS[stored] || REPEAT_SPEEDS.normal;
}

// #598 — haptic tick: only on explicit Ctrl/Alt taps, only when the user
// enabled it and the platform exposes navigator.vibrate (iOS/Safari = no-op).
function hapticsEnabled() {
    try { return localStorage.getItem(HAPTICS_KEY) === 'on'; } catch { return false; }
}

function hapticTick() {
    if (!hapticsEnabled()) return;
    if (typeof navigator.vibrate !== 'function') return;
    try { navigator.vibrate(10); } catch { /* ignore */ }
}

// #736 — double-tap window read (250/350/500 ms, default 350)
function doubleTapWindowMs() {
    try {
        const v = localStorage.getItem(DOUBLE_TAP_KEY) || '350';
        const opt = DOUBLE_TAP_OPTIONS.find(o => o.value === v);
        return opt ? opt.ms : 350;
    } catch { return 350; }
}

// #598 — Fn page state: a separate toggle (not a character modifier like
// keyMod) that swaps the arrow/nav groups for the F1–F12 groups.
let fnArmed = false;

function setFnPage(on) {
    fnArmed = on;
    if (!els.keybar) return;
    els.keybar.querySelectorAll('.term-key-fn').forEach((btn) => {
        btn.setAttribute('aria-pressed', String(on));
    });
    // #597 — the hidden state is layout-aware now (a group hidden by the stored
    // layout stays hidden when the F page closes); one place computes it.
    syncKeybarVisibility();
}

// #597 — customizable layout: which groups appear, in what order. The three
// original groups plus the #596 character row are reorderable/hideable; the
// F-key pages stay fixed (they are the Fn page). Stored client-side only.
const KEYBAR_GROUP_IDS = ['mod', 'arrows', 'nav', 'chars'];
const KEYBAR_GROUP_LABELS = {
    mod: 'Modifiers & basics',
    arrows: 'Arrows',
    nav: 'Navigation',
    chars: 'Special characters',
};

function defaultKeybarLayout() {
    return { v: 1, order: [...KEYBAR_GROUP_IDS], hidden: [] };
}

// True when `arr` is a list of known, duplicate-free group ids.
function isKnownIdList(arr) {
    if (!Array.isArray(arr)) return false;
    const seen = new Set();
    for (const id of arr) {
        if (!KEYBAR_GROUP_IDS.includes(id) || seen.has(id)) return false;
        seen.add(id);
    }
    return true;
}

// Schema-validated parse: anything unexpected (old version, unknown/missing/
// duplicated ids, wrong types) falls back to the default layout — a corrupt
// stored value must never brick the bar or throw at boot.
function parseKeybarLayout(raw) {
    const fallback = defaultKeybarLayout();
    if (!raw) return fallback;
    let data;
    try { data = JSON.parse(raw); } catch { return fallback; }
    if (!data || typeof data !== 'object' || data.v !== 1) return fallback;
    if (!Array.isArray(data.order) || data.order.length !== KEYBAR_GROUP_IDS.length) return fallback;
    if (!isKnownIdList(data.order) || !isKnownIdList(data.hidden)) return fallback;
    return { v: 1, order: [...data.order], hidden: [...data.hidden] };
}

let keybarLayout = defaultKeybarLayout();

function loadKeybarLayout() {
    let raw = null;
    try { raw = localStorage.getItem(KEYBAR_LAYOUT_KEY); } catch { /* ignore */ }
    keybarLayout = parseKeybarLayout(raw);
}

function saveKeybarLayout() {
    try { localStorage.setItem(KEYBAR_LAYOUT_KEY, JSON.stringify(keybarLayout)); } catch { /* ignore */ }
}

// DOM order + visibility follow the layout. The F-key pages are appended last
// (fixed); the edit panel is not a .term-keygroup and keeps its place.
function applyKeybarLayout() {
    if (!els.keybar) return;
    // Hiding the modifier group also hides Fn/Ctrl/Alt/Esc/Tab — disarm the F
    // page so the bar never shows an unreachable armed state.
    if (keybarLayout.hidden.includes('mod') && fnArmed) setFnPage(false);
    const byId = {};
    for (const group of els.keybar.querySelectorAll('.term-keygroup[data-keygroup]')) {
        byId[group.dataset.keygroup] = group;
    }
    for (const id of keybarLayout.order) {
        const group = byId[id];
        if (group) els.keybar.appendChild(group); // appendChild moves the node
    }
    for (const group of els.keybar.querySelectorAll('.term-keygroup.term-fgroup')) {
        els.keybar.appendChild(group);
    }
    syncKeybarVisibility();
}

// One place computing each group's hidden state: layout-hidden, the Fn page
// swap (arrows/nav/chars hide while F-pages are up), or visible.
function syncKeybarVisibility() {
    if (!els.keybar) return;
    for (const group of els.keybar.querySelectorAll('.term-keygroup')) {
        const id = group.dataset.keygroup;
        if (group.classList.contains('term-fgroup')) {
            group.hidden = !fnArmed;
        } else if (id && keybarLayout.hidden.includes(id)) {
            group.hidden = true; // hidden by the stored layout (#597)
        } else if (!group.querySelector('.term-key-fn')) {
            group.hidden = fnArmed; // arrows/nav/chars hide while the F page is up
        } else {
            group.hidden = false;   // the Fn/Ctrl/Alt group stays reachable
        }
    }
}

// #597 — edit mode: the menu's "Customize key bar" opens a layout editor above
// the live bar; rows reorder/hide the four customizable groups, changes persist
// immediately (localStorage) and survive reloads/tab switches. Fn is disarmed
// on entry — editing the normal layout while the F page is up would confuse.
let keybarEditing = false;

function renderKeybarEditPanel() {
    if (!els.keybarRows) return;
    els.keybarRows.textContent = '';
    keybarLayout.order.forEach((id, index) => {
        const row = document.createElement('div');
        row.className = 'term-kb-edit-row';
        const label = document.createElement('span');
        label.className = 'term-kb-edit-label';
        const isHidden = keybarLayout.hidden.includes(id);
        label.textContent = KEYBAR_GROUP_LABELS[id] + (isHidden ? ' — hidden' : '');

        const up = document.createElement('button');
        up.type = 'button';
        up.textContent = '↑';
        up.setAttribute('aria-label', `Move ${KEYBAR_GROUP_LABELS[id]} up`);
        up.disabled = index === 0;
        up.addEventListener('click', () => moveKeybarGroup(id, -1));

        const down = document.createElement('button');
        down.type = 'button';
        down.textContent = '↓';
        down.setAttribute('aria-label', `Move ${KEYBAR_GROUP_LABELS[id]} down`);
        down.disabled = index === keybarLayout.order.length - 1;
        down.addEventListener('click', () => moveKeybarGroup(id, 1));

        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.textContent = isHidden ? 'Show' : 'Hide';
        toggle.setAttribute('aria-label', `${isHidden ? 'Show' : 'Hide'} ${KEYBAR_GROUP_LABELS[id]}`);
        toggle.setAttribute('aria-pressed', String(isHidden));
        toggle.addEventListener('click', () => toggleKeybarGroupHidden(id));

        row.append(label, up, down, toggle);
        els.keybarRows.append(row);
    });
}

function moveKeybarGroup(id, delta) {
    const order = keybarLayout.order;
    const from = order.indexOf(id);
    const to = from + delta;
    if (from < 0 || to < 0 || to >= order.length) return;
    order.splice(to, 0, order.splice(from, 1)[0]);
    saveKeybarLayout();
    applyKeybarLayout();
    renderKeybarEditPanel();
}

function toggleKeybarGroupHidden(id) {
    const hidden = keybarLayout.hidden;
    const at = hidden.indexOf(id);
    if (at >= 0) hidden.splice(at, 1);
    else hidden.push(id);
    saveKeybarLayout();
    applyKeybarLayout();
    renderKeybarEditPanel();
}

function enterKeybarEdit() {
    if (!els.keybar || keybarEditing) return;
    keybarEditing = true;
    if (fnArmed) setFnPage(false); // the editor works on the normal page
    if (els.menu) els.menu.hidden = true;
    if (els.menuBtn) els.menuBtn.setAttribute('aria-expanded', 'false');
    if (els.keybarEdit) els.keybarEdit.hidden = false;
    renderKeybarEditPanel();
    // focus first control for a11y
    setTimeout(() => {
        const firstBtn = els.keybarEdit?.querySelector('button');
        firstBtn?.focus();
    }, 0);
}

function exitKeybarEdit() {
    if (!keybarEditing) return;
    keybarEditing = false;
    if (els.keybarEdit) els.keybarEdit.hidden = true;
    activeTab()?.term?.focus();
}

const keyMod = { ctrl: false, alt: false };
const keybarRepeatStoppers = [];    // filled by initKeyBar; fired on window blur

// #595 — long-press + drag steering: while an arrow is held, sliding the finger
// onto another arrow switches the repeat stream to that direction (one frame at
// once, then repeating with no restart delay — the stream stays continuous);
// sliding off every arrow stops it (#594 paths). One hold at a time; a second
// finger on an arrow is ignored so it cannot corrupt the steered stream.
const arrowHold = { btn: null };       // the arrow currently owning the hold
const arrowControls = new Map();       // repeat key → {takeOver, yieldHold, stop}

// #738 — scrub anchor: hold keybar background and slide left/right to scrub arrows
const scrubAnchor = { active: false, pointerId: null, startX: 0, currentArrow: null, moved: false };
const SCRUB_THRESHOLD = 12; // px movement to start scrubbing

function endArrowHold() {
    if (!arrowHold.btn) return;
    const controls = arrowControls.get(arrowHold.btn);
    if (controls) controls.stop();     // full stop: timers + disarm (#593/#594)
    arrowHold.btn = null;
}

function stopScrubAnchor() {
    if (!scrubAnchor.active) return;
    if (scrubAnchor.currentArrow) {
        const controls = arrowControls.get(scrubAnchor.currentArrow);
        if (controls) controls.stop();
        scrubAnchor.currentArrow = null;
    }
    scrubAnchor.active = false;
    scrubAnchor.pointerId = null;
    scrubAnchor.moved = false;
}

// The arrow key whose rect contains the point, with a tolerance that covers the
// 6 px gaps between keys — a finger crossing a gap still finds the key it heads for.
function arrowUnderPoint(x, y) {
    if (!els.keybar) return null;
    for (const btn of els.keybar.querySelectorAll('.term-key[data-repeat]')) {
        const r = btn.getBoundingClientRect();
        if (x >= r.left - 10 && x <= r.right + 10 && y >= r.top - 10 && y <= r.bottom + 10) return btn;
    }
    return null;
}

// Steer the held stream to the arrow under (x, y). True = the hold continues
// (possibly in a new direction); false = no arrow there — the caller stops the
// hold (#594 slide-off path). Without an active hold (e.g. after a blur stop)
// steering never restarts anything.
function steerArrowStream(x, y) {
    if (!arrowHold.btn) return false;
    const target = arrowUnderPoint(x, y);
    if (!target) return false;
    if (target === arrowHold.btn) return true; // already steering there
    const from = arrowControls.get(arrowHold.btn);
    const to = arrowControls.get(target);
    if (!from || !to) return false;
    from.yieldHold(); // clear the old direction's timers, keep armed modifiers
    to.takeOver();    // new direction: one frame now, then continuous repeat
    arrowHold.btn = target;
    hapticTick(); // #737 — short tick on direction change when haptics enabled
    return true;
}

// #595 — send one raw sequence from a gesture (no key button involved): the
// double-tap-on-background Tab. No modifier consumption — the gesture is raw.
function sendKeybarRaw(seq) {
    const tab = activeTab();
    if (!tab || !tab.ws || tab.ws.readyState !== WebSocket.OPEN) return;
    try { tab.ws.send(encoder.encode(seq)); } catch { /* ignore */ }
    tab.term?.focus();
}

// #595/#594 — one pointermove path for every sequence key. Plain keys only need
// the slide-off stop; arrows additionally resolve the direction under the finger
// on every move, so steering follows the finger and not the capture target.
function onKeybarPointerMove(btn, isRepeat, view, e) {
    if (!view.isActive()) return;
    const r = btn.getBoundingClientRect();
    const inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
    if (inside && (!isRepeat || arrowHold.btn === btn)) return; // normal repeat / plain key
    if (!isRepeat) {
        view.stopRepeat();
        view.clearPointer(); // a gesture ending off-key must not swallow the next click
        return;
    }
    if (steerArrowStream(e.clientX, e.clientY)) return;
    endArrowHold();
    view.stopRepeat();
    view.clearPointer();
}

// data-seq attributes carry literal text like "\x1b[D" — turn it into real bytes.
function decodeKeySeq(seq) {
    return seq.replace(/\\x1b/g, '\x1b').replace(/\\t/g, '\t');
}

// Ctrl+<char> → the control character a hardware keyboard would send.
function ctrlChar(ch) {
    const code = ch.charCodeAt(0);
    if (code >= 97 && code <= 122) return String.fromCharCode(code - 96); // a–z → \x01–\x1a
    if (code >= 65 && code <= 90) return String.fromCharCode(code - 64);  // A–Z
    const specials = { '[': 27, '\\': 28, ']': 29, '^': 30, '_': 31 };
    return Object.prototype.hasOwnProperty.call(specials, ch) ? String.fromCharCode(specials[ch]) : null;
}

// Remap one typed character while a modifier is armed (called from term.onData
// and by key-bar character keys, #596). Multi-char data (e.g. a paste) passes
// through untouched and keeps the modifier armed.
function consumeKeyModifier(data) {
    if (!keyMod.ctrl && !keyMod.alt) return data;
    if (data.length !== 1) return data;
    const useCtrl = keyMod.ctrl; // Ctrl wins when both are somehow armed
    disarmKeyModifiers();
    if (useCtrl) {
        const cc = ctrlChar(data);
        return cc !== null ? cc : data;
    }
    return '\x1b' + data; // Alt/Meta prefix
}

function disarmKeyModifiers() {
    if (!keyMod.ctrl && !keyMod.alt) return;
    keyMod.ctrl = false;
    keyMod.alt = false;
    syncKeyModButtons();
}

function syncKeyModButtons() {
    if (!els.keybar) return;
    els.keybar.querySelectorAll('.term-key-mod').forEach((btn) => {
        btn.setAttribute('aria-pressed', String(keyMod[btn.dataset.mod] === true));
    });
}

// Bind one sequence key: tap sends once; data-repeat arrows also auto-repeat
// while held (pointerdown → delay → interval, stopped on release/leave/blur).
function bindKeybarSeqKey(btn, stoppers) {
    const isRepeat = btn.hasAttribute('data-repeat');
    let repeatTimer = null;
    let repeatInterval = null;
    let pointerActive = false; // set on pointerdown, consumed by the trailing click

    const send = () => {
        const tab = activeTab();
        if (!tab || !tab.ws || tab.ws.readyState !== WebSocket.OPEN) return;
        let seq = decodeKeySeq(btn.dataset.seq || '');
        // Ctrl+←/→ = word motion (\x1b[1;5D/C). Non-repeat keys consume an
        // armed modifier immediately; repeat keys keep it for the whole hold
        // and disarm on release (see stopRepeat). F-keys are raw xterm
        // sequences (#598): an armed Ctrl/Alt never modifies them.
        const isFKey = btn.hasAttribute('data-fkey');
        if (!isFKey) {
            if (keyMod.ctrl && (btn.dataset.dir === 'left' || btn.dataset.dir === 'right')) {
                seq = btn.dataset.dir === 'left' ? '\x1b[1;5D' : '\x1b[1;5C';
            }
            // #596 — character keys (/ | ~ - _ .) remap an armed Ctrl/Alt exactly
            // like the same character typed on the soft keyboard: Ctrl+_ → \x1f,
            // Alt+/ → \x1b/; a character without a control mapping (Ctrl+/) sends
            // itself. consumeKeyModifier disarms afterwards, like every other
            // consumption path.
            if (btn.dataset.char !== undefined) {
                seq = consumeKeyModifier(seq);
            } else if (!isRepeat) {
                disarmKeyModifiers();
            }
        }
        try { tab.ws.send(encoder.encode(seq)); } catch { /* ignore */ }
        // #598 — tapping an F-key sends it and returns to the normal page.
        if (isFKey && fnArmed) setFnPage(false);
        tab.term?.focus();
    };

    const clearTimers = () => {
        clearTimeout(repeatTimer);
        clearInterval(repeatInterval);
        repeatTimer = null;
        repeatInterval = null;
    };
    const stopRepeat = () => {
        clearTimers();
        disarmKeyModifiers();
    };
    if (isRepeat) {
        // #595 — controls for long-press + drag steering (see steerArrowStream).
        arrowControls.set(btn, {
            takeOver: () => {
                clearTimers();
                send();
                repeatInterval = setInterval(send, repeatSpeed().interval);
            },
            // Another key took over: clear this key's timers but keep the armed
            // modifiers — the hold (and its Ctrl/Alt) continues.
            yieldHold: () => { clearTimers(); },
            stop: stopRepeat,
        });
    }

    btn.addEventListener('pointerdown', (e) => {
        e.preventDefault(); // keep xterm focused; no selection/scroll
        // #595 — one arrow hold at a time; a second finger must not corrupt the
        // steered stream.
        if (isRepeat && arrowHold.btn) return;
        pointerActive = true;
        clearTimers();
        send();
        if (!isRepeat) return;
        arrowHold.btn = btn; // #595 — this key owns the hold until a stop path
        // #598 — read the speed at press time so menu changes apply live.
        const speed = repeatSpeed();
        repeatTimer = setTimeout(() => {
            repeatInterval = setInterval(send, speed.interval);
        }, speed.delay);
    });
    if (isRepeat) {
        // #595 — release/cancel end the whole hold (after steering, the active
        // direction may belong to another key). pointerleave is the mouse path:
        // leaving the pressed key toward another arrow steers instead of stops;
        // touch never fires pointerleave mid-drag (capture routes every move to
        // the pressed key, handled in pointermove below).
        const endHold = () => { endArrowHold(); stopRepeat(); };
        btn.addEventListener('pointerup', endHold);
        btn.addEventListener('pointercancel', endHold);
        btn.addEventListener('pointerleave', (e) => {
            if (typeof e.clientX === 'number' && steerArrowStream(e.clientX, e.clientY)) {
                pointerActive = false; // the gesture moved to another key
                return;
            }
            endHold();
        });
    } else {
        for (const ev of ['pointerup', 'pointercancel', 'pointerleave']) {
            btn.addEventListener(ev, stopRepeat);
        }
    }
    // A gesture that ends without a click (drag off / cancel) must not leave
    // the flag set — otherwise the next keyboard activation would be swallowed.
    const clearPointer = () => { pointerActive = false; };
    btn.addEventListener('pointercancel', clearPointer);
    btn.addEventListener('pointerleave', clearPointer);
    // Touch implicitly captures the pointer to the press target, so
    // pointerleave never fires mid-drag — detect a finger sliding off the key
    // from the pointermove coordinates instead (mouse and touch alike). Without
    // this, auto-repeat would keep running until lift after sliding off (#594).
    btn.addEventListener('pointermove', (e) => onKeybarPointerMove(btn, isRepeat, {
        isActive: () => pointerActive,
        stopRepeat,
        clearPointer: () => { pointerActive = false; },
    }, e));
    stoppers.push(stopRepeat);

    // Keyboard activation (Enter/Space on a focused button) arrives with no
    // preceding pointer gesture and click.detail === 0 — that is the only path
    // that sends here. Pointer taps/holds already sent on pointerdown, so their
    // trailing click (detail > 0, including the one fired after releasing a
    // long press) must not fire a second, phantom keypress.
    btn.addEventListener('click', (e) => {
        if (pointerActive || e.detail > 0) {
            pointerActive = false;
            return;
        }
        send();
        disarmKeyModifiers();
    });
}

function initKeyBar() {
    if (!els.keybar) return;
    const mq = window.matchMedia('(pointer: coarse)');
    const updateVisibility = () => {
        els.keybar.hidden = !mq.matches;
        // #597 — the editor entry only makes sense where the bar is visible.
        if (els.keybarCustomize) els.keybarCustomize.hidden = !mq.matches;
    };
    updateVisibility();
    mq.addEventListener?.('change', updateVisibility);

    // Long-press must not pop the context menu or start a text selection.
    els.keybar.addEventListener('contextmenu', (e) => e.preventDefault());

    // Sticky modifier toggles (Ctrl / Alt). Arming one disarms the other.
    els.keybar.querySelectorAll('.term-key-mod').forEach((btn) => {
        btn.addEventListener('pointerdown', (e) => { e.preventDefault(); });
        btn.addEventListener('click', () => {
            const mod = btn.dataset.mod;
            const next = !keyMod[mod];
            keyMod.ctrl = false;
            keyMod.alt = false;
            keyMod[mod] = next;
            syncKeyModButtons();
            hapticTick(); // #598 — tick on every explicit arm/disarm tap
            activeTab()?.term?.focus(); // keep typing flowing into xterm
        });
    });

    // #598 — Fn toggles the F1–F12 page (separate state, not a character modifier).
    els.keybar.querySelectorAll('.term-key-fn').forEach((btn) => {
        btn.addEventListener('pointerdown', (e) => { e.preventDefault(); });
        btn.addEventListener('click', () => {
            setFnPage(!fnArmed);
            activeTab()?.term?.focus();
        });
    });

    els.keybar.querySelectorAll('.term-key[data-seq]').forEach((btn) => bindKeybarSeqKey(btn, keybarRepeatStoppers));
    // #595 — a blurred hold must stop the steered direction too (after steering,
    // the active key may differ from the pressed one).
    keybarRepeatStoppers.push(endArrowHold);

    // #595 — double-tap on the bar background (gaps/padding, never a key) inserts
    // Tab: keys keep their single-tap semantics and the phantom-click guard is
    // untouched. Two background taps within configurable window send one raw Tab.
    let lastBgTapAt = 0;
    els.keybar.addEventListener('pointerdown', (e) => {
        if (keybarEditing) return;
        if (e.target instanceof Element && e.target.closest('.term-key')) return;
        e.preventDefault(); // no selection/zoom side effects from rapid taps
        const now = performance.now();
        const windowMs = doubleTapWindowMs();
        if (now - lastBgTapAt <= windowMs) {
            lastBgTapAt = 0;
            sendKeybarRaw('\t');
        } else {
            lastBgTapAt = now;
        }
    });

    // #738 — scrub anchor: hold background and slide left/right to scrub arrows
    els.keybar.addEventListener('pointerdown', (e) => {
        if (keybarEditing) return;
        if (e.target instanceof Element && e.target.closest('.term-key')) return;
        e.preventDefault();
        try { e.target.setPointerCapture(e.pointerId); } catch {}
        scrubAnchor.active = true;
        scrubAnchor.pointerId = e.pointerId;
        scrubAnchor.startX = e.clientX;
        scrubAnchor.moved = false;
        scrubAnchor.currentArrow = null;
    });
    els.keybar.addEventListener('pointermove', (e) => {
        if (!scrubAnchor.active || e.pointerId !== scrubAnchor.pointerId) return;
        const deltaX = e.clientX - scrubAnchor.startX;
        if (Math.abs(deltaX) < SCRUB_THRESHOLD && !scrubAnchor.moved) return;
        scrubAnchor.moved = true;
        const direction = deltaX > 0 ? 'right' : 'left';
        const arrowBtn = [...els.keybar.querySelectorAll('.term-key[data-repeat][data-dir]')].find(btn => btn.dataset.dir === direction);
        if (!arrowBtn) return;
        if (scrubAnchor.currentArrow === arrowBtn) return;
        if (scrubAnchor.currentArrow) {
            const prevControls = arrowControls.get(scrubAnchor.currentArrow);
            if (prevControls) prevControls.yieldHold();
        }
        const controls = arrowControls.get(arrowBtn);
        if (controls) {
            controls.takeOver();
            scrubAnchor.currentArrow = arrowBtn;
        }
    });
    const stopScrub = () => { stopScrubAnchor(); };
    els.keybar.addEventListener('pointerup', (e) => { if (scrubAnchor.active && e.pointerId === scrubAnchor.pointerId) stopScrub(); });
    els.keybar.addEventListener('pointercancel', (e) => { if (scrubAnchor.active && e.pointerId === scrubAnchor.pointerId) stopScrub(); });
    els.keybar.addEventListener('pointerleave', () => { if (scrubAnchor.active) stopScrub(); });
    keybarRepeatStoppers.push(stopScrub);

    // #597 — load/apply the stored layout and wire the editor (menu entry +
    // panel buttons). The default layout keeps the historic DOM order.
    loadKeybarLayout();
    applyKeybarLayout();
    els.keybarCustomize?.addEventListener('click', enterKeybarEdit);
    els.keybarReset?.addEventListener('click', () => {
        keybarLayout = defaultKeybarLayout();
        saveKeybarLayout();
        applyKeybarLayout();
        renderKeybarEditPanel();
    });
    els.keybarDone?.addEventListener('click', exitKeybarEdit);

    // Escape closes the editor (a11y)
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && keybarEditing) {
            e.stopPropagation();
            e.preventDefault();
            keybarEditing = false;
            if (els.keybarEdit) els.keybarEdit.hidden = true;
            // restore menu visibility so the customize button can receive focus
            if (els.menu) {
                els.menu.hidden = false;
                if (els.menuBtn) els.menuBtn.setAttribute('aria-expanded', 'true');
            }
            els.keybarCustomize?.focus();
        }
    });

    // A held key must not keep repeating after the app loses focus.
    window.addEventListener('blur', () => {
        for (const stop of keybarRepeatStoppers) stop();
    });
}

// ── boot ─────────────────────────────────────────────────────────────────────

async function startMain() {
    try {
        state.options = await apiJsonFetch('/api/terminal/options');
    } catch (error) {
        if (error?.status === 403) { showAdminCard(); return; }
        if (error?.status === 401) { showLogin(); return; }
        showMain();
        renderPill();
        toast(`Could not start the terminal: ${errorText(error)}`, 'error');
        return;
    }
    showMain();
    const saved = loadSavedTabs();
    if (saved) {
        for (const item of saved.tabs) state.tabs.push(makeTab(item));
        state.activeId = saved.active;
        activateTab(saved.active);
        return;
    }
    // Advanced/test escape hatch: `?target=host` (or `container:<name>`,
    // `agent:<name>`) opens that backend target directly, no login prompt.
    const forcedTarget = new URLSearchParams(location.search).get('target');
    if (forcedTarget) {
        const tab = makeTab({ target: forcedTarget, login: loginFromTarget(forcedTarget) });
        state.tabs.push(tab);
        activateTab(tab.id);
        return;
    }
    openNewTab();
}

async function boot() {
    bindEvents();
    initKeyBar();
    applyDensity();

    // Populate the alert-threshold menu from the shared option list.
    for (const option of ALERT_OPTIONS) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        els.alerts.append(node);
    }
    els.alerts.value = localStorage.getItem(ALERTS_KEY) || '30000';

    // #598 — repeat-speed and haptics selects (same pattern as alerts).
    for (const option of REPEAT_OPTIONS) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        els.repeat.append(node);
    }
    els.repeat.value = localStorage.getItem(REPEAT_KEY) || 'normal';
    for (const option of HAPTICS_OPTIONS) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        els.haptics.append(node);
    }
    els.haptics.value = localStorage.getItem(HAPTICS_KEY) || 'off';
    // #736 — double-tap window select
    for (const option of DOUBLE_TAP_OPTIONS) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        els.doubleTap.append(node);
    }
    els.doubleTap.value = localStorage.getItem(DOUBLE_TAP_KEY) || '350';

    if (!authed()) { showLogin(); return; }
    await startMain();

    // Service worker: precached shell + install prompt (same as the other PWAs).
    if (window.isSecureContext && 'serviceWorker' in navigator) {
        navigator.serviceWorker.register('/sw.js').catch((error) => {
            log('warn', 'terminal-pwa', 'SW registration failed', { detail: String(error) });
        });
    }
}

boot().catch((error) => {
    log('error', 'terminal-pwa', 'boot failed', { detail: String(error) });
    showMain();
    renderPill();
});
