// EthOS Terminal — standalone PWA at /terminal (issue #4, docs/terminal-pwa.md).
//
// Installable phone/desktop client for the browser terminal: one xterm session
// over `WS /ws/terminal/{target}` (same backend and wire protocol as the
// desktop window), tmux persistence via a per-page sid, a target picker fed by
// `/api/terminal/options`, and notifications when something finishes — a long
// command completing (OSC marker from the injected PROMPT_COMMAND, parsed by
// ./completion.js) or the session ending (shell exit / agent CLI done).
//
// Admin-only by construction: every terminal target bypasses path_scope, so
// the backend answers 403/close-4003 for non-admins and this page shows an
// explanatory card instead of a dead terminal.

import { getToken, setToken, getCurrentClaims, apiJsonFetch } from '../core/api.js';
import { connectWs } from '../core/ws.js';
import { notify, desktopNotify, requestNotificationPermission } from '../core/notification-center.js';
import { log } from '../core/logger.js';
import '../core/error-reporter.js';
import { createCompletionWatcher } from './completion.js';
import { createOsc52Tap } from '../core/osc52-clipboard.js';
import { attachImagePaste, pasteImageFiles } from '../core/terminal-paste-image.js';

const SID_KEY = '***';
const TARGET_KEY = '***';
const ALERTS_KEY = '***';
const VALID_SID = /^[A-Za-z0-9_-]{8,64}$/;
// Alert thresholds offered in the menu; "off" disables command-finished alerts.
const ALERT_OPTIONS = [
    { value: 'off', label: 'Alerts off', ms: Infinity },
    { value: '10000', label: 'After 10 s', ms: 10_000 },
    { value: '30000', label: 'After 30 s', ms: 30_000 },
    { value: '120000', label: 'After 2 min', ms: 120_000 },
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
    theme: $('term-theme'),
    desktop: $('term-desktop-link'),
    logout: $('term-logout'),
    target: $('term-target'),
    termHost: $('term-host'),
};

const state = {
    options: null,          // /api/terminal/options payload
    target: 'host',
    session: null,          // live session object or null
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

function setStatus(kind, text) {
    els.pill.className = `term-pill ${PILL_CLASS[kind] || ''}`.trim();
    els.pill.textContent = text;
}

// ── target picker ────────────────────────────────────────────────────────────

function alertThresholdMs() {
    const stored = localStorage.getItem(ALERTS_KEY) || '30000';
    const option = ALERT_OPTIONS.find((o) => o.value === stored);
    return option ? option.ms : 30_000;
}

/** Build the <select> from /api/terminal/options + running containers. */
async function loadTargets() {
    const opts = await apiJsonFetch('/api/terminal/options');   // throws 403 for non-admins
    state.options = opts;

    let containers = [];
    try {
        const data = await apiJsonFetch('/api/containers');
        containers = (data && Array.isArray(data.containers) ? data.containers : [])
            .filter((c) => c.status === 'running');
    } catch { /* docker unavailable — skip the group */ }

    const select = els.target;
    select.innerHTML = '';
    const addGroup = (label) => {
        const group = document.createElement('optgroup');
        group.label = label;
        select.append(group);
        return group;
    };
    const addOption = (group, value, label) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = label;
        group.append(option);
    };

    const hostGroup = addGroup('Host');
    addOption(hostGroup, 'host', 'Host shell');
    if (opts && opts.sudo_available) addOption(hostGroup, 'sudo', 'Sudo shell');

    const users = (opts && Array.isArray(opts.users)) ? opts.users : [];
    if (users.length) {
        const userGroup = addGroup('Users');
        for (const u of users) {
            const suffix = opts.server_user === u.username ? ' (server)' : '';
            addOption(userGroup, `user:${u.username}`, `${u.username}${suffix}`);
        }
    }

    const agents = (opts && Array.isArray(opts.agents)) ? opts.agents : [];
    if (agents.length) {
        const agentGroup = addGroup('AI agents');
        for (const a of agents) addOption(agentGroup, `agent:${a.name}`, a.label || a.name);
    }

    if (containers.length) {
        const containerGroup = addGroup('Containers');
        for (const c of containers) addOption(containerGroup, `container:${c.name}`, c.name);
    }

    // Initial target: ?target= param > remembered > host. All validated against
    // the options we just loaded — never connect to an arbitrary string.
    const params = new URLSearchParams(location.search);
    const wanted = params.get('target') || localStorage.getItem(TARGET_KEY) || 'host';
    const known = [...select.options].some((o) => o.value === wanted);
    state.target = known ? wanted : 'host';
    select.value = state.target;
}

// ── session id (tmux persistence) ────────────────────────────────────────────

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

/**
 * Boot sid for the first session after a page load — persisted in
 * sessionStorage so a reload re-attaches to the same tmux session instead of
 * orphaning it. A target switch gets a fresh sid on purpose: tmux
 * `new-session -A` would otherwise re-attach to the *previous* target's shell.
 */
let _bootSid;
try {
    const stored = sessionStorage.getItem(SID_KEY);
    _bootSid = (stored && VALID_SID.test(stored)) ? stored : newSid();
    sessionStorage.setItem(SID_KEY, _bootSid);
} catch {
    _bootSid = newSid();   // storage unavailable — ephemeral sid is fine
}

function takeBootSid() {
    const sid = _bootSid;
    _bootSid = undefined;
    return sid || newSid();
}

// ── xterm + WebSocket session ────────────────────────────────────────────────

const decoder = new TextDecoder();
let term = null;
let fitAddon = null;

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

// OSC 52 tap: pi and friends copy terminal selections by writing
// `ESC ] 52;c;<base64>` — xterm.js ignores it, so we decode it here and put
// the text into the browser clipboard (core/osc52-clipboard.js).
const osc52Tap = createOsc52Tap();

const watcher = createCompletionWatcher({
    thresholdMs: alertThresholdMs(),
    onDone: ({ exitCode, elapsedMs }) => {
        const seconds = Math.round(elapsedMs / 1000);
        const when = seconds >= 90 ? `${Math.round(seconds / 60)} min` : `${seconds} s`;
        const message = `Command finished after ${when} (exit ${exitCode})`;
        toast(message, exitCode === 0 ? 'success' : 'warning');
        desktopNotify({ title: 'EthOS Terminal — command finished', message, tag: 'ethos-terminal-done' });
    },
});

function ensureTerm() {
    if (term || typeof window.Terminal === 'undefined') return term;
    term = new window.Terminal({
        cursorBlink: true,
        fontSize: 13,
        fontFamily: "'JetBrains Mono','Fira Code',Consolas,'Courier New',monospace",
        scrollback: 3000,
        theme: termTheme(),
    });
    fitAddon = new window.FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(els.termHost);
    // Let the browser handle Ctrl/Cmd+V (paste) and Ctrl/Cmd+C with a selection
    // (copy) — same reasoning as the desktop app (apps/terminal.js).
    term.attachCustomKeyEventHandler((ev) => {
        if (ev.type === 'keydown' && ev.key.toLowerCase() === 'v' && (ev.ctrlKey || ev.metaKey) && !ev.altKey) {
            return false;
        }
        if (ev.type === 'keydown' && ev.key.toLowerCase() === 'c' && (ev.ctrlKey || ev.metaKey) && !ev.altKey && term.hasSelection()) {
            return false;
        }
        return true;
    });
    term.onData((data) => {
        const s = state.session;
        if (s && s.ws && s.ws.readyState === WebSocket.OPEN) {
            s.ws.send(encoder.encode(data));
        }
        if (data.includes('\r') || data.includes('\n')) watcher.noteEnter();
    });
    // Clipboard image paste + drag & drop (parity with the desktop app,
    // apps/terminal.js): shared core helper — capture-phase paste listener,
    // multi-image support, POSIX quoting of the returned path. The path is
    // inserted as keyboard input, never executed.
    attachImagePaste(els.termHost, {
        getTarget: () => (state.session ? state.session.target : (state.target || 'host')),
        getSid: () => (state.session && state.session.sid) || '',
        insert: (text) => {
            if (term) {
                term.focus();
                term.paste(text);
            }
        },
    });

    els.termHost.addEventListener('pointerdown', () => term.focus());

    // Theme follows the page (light/dark toggle in the menu).
    new MutationObserver(() => { if (term) term.options.theme = termTheme(); })
        .observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });

    const ro = new ResizeObserver(() => {
        if (!fitAddon || !term) return;
        try { fitAddon.fit(); sendResize(); } catch { /* hidden — refit on next resize */ }
    });
    ro.observe(els.termHost);
    return term;
}

/**
 * "Paste image" menu button — phones have no Ctrl+V: the system paste menu
 * does not always deliver an image through a `paste` event, so read the
 * clipboard explicitly (navigator.clipboard.read(); needs a user gesture and
 * a secure context). Upload + insert go through the shared core helper.
 */
async function pasteImageFromClipboard() {
    toggleMenu(false);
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
        const s = state.session;
        await pasteImageFiles(files, {
            target: s ? s.target : (state.target || 'host'),
            sid: (s && s.sid) || '',
            insert: (text) => {
                if (term) {
                    term.focus();
                    term.paste(text);
                }
            },
        });
    } catch (err) {
        const detail = err?.detail || err?.message || 'Clipboard read failed';
        log('error', `Terminal image paste (clipboard.read) failed: ${detail}`, '', { source: 'browser:terminal-pwa' });
        toast(`Image paste failed: ${detail}`, 'error');
    }
}

const encoder = new TextEncoder();

function sendResize() {
    const s = state.session;
    if (!s || !s.ws || s.ws.readyState !== WebSocket.OPEN || !term) return;
    const cols = term.cols, rows = term.rows;
    if (!cols || !rows) return;
    try { s.ws.send(JSON.stringify({ type: 'resize', cols, rows })); } catch { /* ignore */ }
}

function closeSession() {
    const s = state.session;
    state.session = null;
    watcher.reset();
    if (!s) return;
    s.intentionalClose = true;
    if (s.ws) { try { s.ws.close(); } catch { /* ignore */ } s.ws = null; }
}

async function connect(target) {
    closeSession();
    state.target = target;
    try { localStorage.setItem(TARGET_KEY, target); } catch { /* ignore */ }
    if (els.target.value !== target) els.target.value = target;
    if (!ensureTerm()) {
        setStatus('error', 'xterm.js failed to load — reload the page');
        return;
    }
    try { fitAddon.fit(); } catch { /* ignore */ }

    const s = {
        target,
        sid: takeBootSid(),
        ws: null,
        intentionalClose: false,
        ownCloseMsg: false,
        wasConnected: false,
        endNotified: false,
    };
    state.session = s;
    term.write(`\x1b[90mConnecting to ${target}…\x1b[0m\r\n`);
    setStatus('connecting', `connecting → ${target}`);

    // core/ws.js appends the JWT, handles jittered backoff and stop codes;
    // tmux re-attaches on reconnect (docs/terminal.md).
    osc52Tap.reset(); // fresh tmux attach — drop any partial sequence from before
    s.ws = connectWs(`/ws/terminal/${encodeURIComponent(target)}?sid=${s.sid}`, (data) => {
        if (state.session !== s || !term) return;
        if (typeof data === 'string') {
            term.write(data);
            watcher.feed(data);
            osc52Tap.feed(data);
        } else if (data instanceof ArrayBuffer) {
            const bytes = new Uint8Array(data);
            term.write(bytes);
            // stream:true keeps multi-byte characters intact across chunks.
            const text = decoder.decode(bytes, { stream: true });
            watcher.feed(text);
            osc52Tap.feed(text);
        }
    }, {
        appId: 'terminal-pwa',
        isJson: false,
        name: `terminal-pwa:${target}`,
        stopOnCodes: [1000, 4002, 4003, 4004],
        heartbeatMs: 30_000,
        onOpen: (ws) => {
            ws.binaryType = 'arraybuffer';
            if (state.session !== s) return;
            s.wasConnected = true;
            setStatus('connected', target);
            sendResize();
            term.focus();
        },
        onClose: (ev) => {
            if (state.session !== s || s.intentionalClose) return;
            s.ownCloseMsg = true;
            const code = ev && ev.code;
            if (code === 1000) {
                setStatus('disconnected', 'shell exited');
                // "pi ended a task" / command chain done: the session itself
                // ended. Notify once per connection generation, but only when
                // the session had actually run something.
                if (s.wasConnected && !s.endNotified) {
                    s.endNotified = true;
                    const message = `Session on ${target} ended — shell exited.`;
                    toast(message, 'info');
                    desktopNotify({ title: 'EthOS Terminal — session ended', message, tag: 'ethos-terminal-end' });
                }
                return;
            }
            if (code === 4001) { setStatus('error', 'authentication failed — reload the page'); return; }
            if (code === 4002) { setStatus('error', 'target rejected — pick another target'); return; }
            if (code === 4003) { showAdminCard(); return; }
            if (code === 4004) { setStatus('error', 'invalid working directory'); return; }
        },
        onReconnectScheduled: (delay) => {
            if (state.session !== s) return;
            setStatus('reconnecting', `disconnected — retrying in ${Math.ceil(delay / 1000)}s`);
        },
        onAuthFailure: () => {
            // ws.js treats 4003 as an auth close; codes this page messages
            // itself are suppressed via ownCloseMsg (same as the desktop app).
            if (state.session === s && !s.ownCloseMsg) setStatus('error', 'authentication failed — reload the page');
        },
    });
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

function toggleMenu(force) {
    const open = force === undefined ? els.menu.hidden : force;
    els.menu.hidden = !open;
    els.menuBtn.setAttribute('aria-expanded', String(open));
    updateInstallButton();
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
            window.location.reload();
        } catch {
            els.loginError.textContent = 'The NAS is unreachable.';
        } finally {
            button.disabled = false;
        }
    });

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
    els.logout?.addEventListener('click', () => {
        try { localStorage.removeItem('token'); localStorage.removeItem('user'); } catch { /* ignore */ }
        fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
        window.location.reload();
    });

    els.alerts.addEventListener('change', () => {
        try { localStorage.setItem(ALERTS_KEY, els.alerts.value); } catch { /* ignore */ }
        watcher.setThreshold(alertThresholdMs());
    });

    els.target.addEventListener('change', () => {
        const value = els.target.value;
        if (!value || value === state.target) return;
        // Fresh sid per target switch — tmux would re-attach the old shell.
        _bootSid = newSid();
        try { sessionStorage.setItem(SID_KEY, _bootSid); } catch { /* ignore */ }
        connect(value).catch((error) => {
            log('error', 'terminal-pwa', 'connect failed', { detail: errorText(error) });
            setStatus('error', errorText(error));
        });
    });

    window.addEventListener('offline', () => {
        state.offline = true;
        setStatus('offline', 'offline — the terminal needs the NAS');
    });
    window.addEventListener('online', () => {
        state.offline = false;
        const s = state.session;
        setStatus(s && s.ws && s.ws.readyState === WebSocket.OPEN ? 'connected' : 'disconnected',
            s ? s.target : 'disconnected');
    });

    window.addEventListener('beforeinstallprompt', (event) => {
        event.preventDefault();
        state.installPrompt = event;
        updateInstallButton();
    });

    // Closing the page must not leave the PTY orphaned when tmux is absent.
    window.addEventListener('pagehide', () => {
        const s = state.session;
        if (s && s.ws) { try { s.ws.close(); } catch { /* ignore */ } }
    });
}

// ── boot ─────────────────────────────────────────────────────────────────────

async function boot() {
    bindEvents();

    // Populate the alert-threshold menu from the shared option list.
    for (const option of ALERT_OPTIONS) {
        const node = document.createElement('option');
        node.value = option.value;
        node.textContent = option.label;
        els.alerts.append(node);
    }
    els.alerts.value = localStorage.getItem(ALERTS_KEY) || '30000';
    watcher.setThreshold(alertThresholdMs());

    if (!authed()) { showLogin(); return; }

    try {
        await loadTargets();
    } catch (error) {
        if (error?.status === 403) { showAdminCard(); return; }
        if (error?.status === 401) { showLogin(); return; }
        showMain();
        setStatus('error', errorText(error));
        toast(`Could not load terminal targets: ${errorText(error)}`, 'error');
        return;
    }

    showMain();
    try {
        await connect(state.target);
    } catch (error) {
        setStatus('error', errorText(error));
    }

    // Service worker: precached shell + install prompt (same as the other PWAs).
    if (window.isSecureContext && 'serviceWorker' in navigator) {
        navigator.serviceWorker.register('/sw.js').catch((error) => log('warn', 'terminal-pwa', 'SW registration failed', { detail: String(error) }));
    }
}

boot().catch((error) => {
    log('error', 'terminal-pwa', 'boot failed', { detail: String(error) });
    showMain();
    setStatus('error', 'failed to start — reload the page');
});
