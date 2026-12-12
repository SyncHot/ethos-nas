// EthOS Code Editor — standalone phone PWA at /editor (docs/editor-pwa.md).
//
// Phase 0: session check + sign-in card + app shell. The workbench (projects,
// file tree, tabs, CodeMirror, git) lands in the following phases; this file is
// the bootstrap that gets a signed-in user into the shell and owns the shared
// chrome (online/offline pill, install prompt, overflow menu).
//
// Conventions shared with the other PWAs: JWT via core/api.js, diagnostics via
// core/logger.js, error reporting via core/error-reporter.js. Toasts will come
// from core/notification-center.js once the workbench needs them.

import { getCurrentClaims, setToken } from '../core/api.js';
import { logError, setLogContext } from '../core/logger.js';
import '../core/error-reporter.js';

setLogContext({ app: 'editor' });

const $ = (id) => document.getElementById(id);

const els = {
    login: $('ed-login'),
    loginForm: $('ed-login-form'),
    loginError: $('ed-login-error'),
    app: $('ed-app'),
    net: $('ed-net'),
    install: $('ed-install'),
    menuBtn: $('ed-menu-btn'),
    menu: $('ed-menu'),
    content: $('ed-content'),
};

function errorText(error) {
    if (!error) return 'Coś poszło nie tak.';
    if (typeof error === 'string') return error;
    return error.message || String(error);
}

// ── auth ─────────────────────────────────────────────────────────────────────

function authed() {
    const claims = getCurrentClaims();
    if (!claims) return false;
    if (claims.exp && claims.exp * 1000 <= Date.now() + 5000) {
        try { localStorage.removeItem('token'); } catch { /* ignore */ }
        fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
        return false;
    }
    return true;
}

function showLogin(message = '') {
    els.login.hidden = false;
    els.app.hidden = true;
    els.loginError.textContent = message;
    setTimeout(() => $('ed-username')?.focus(), 60);
}

function showApp() {
    els.login.hidden = true;
    els.app.hidden = false;
}

async function login(event) {
    event.preventDefault();
    els.loginError.textContent = '';
    const username = $('ed-username').value.trim();
    const password = $('ed-password').value;
    if (!username || !password) return;
    const submit = $('ed-login-submit');
    submit.disabled = true;
    try {
        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.token) throw new Error(data.detail || 'Nie udało się zalogować');
        setToken(data.token);
        try { localStorage.setItem('token', data.token); } catch { /* ignore */ }
        $('ed-password').value = '';
        showApp();
        await startApp();
    } catch (error) {
        els.loginError.textContent = errorText(error);
    } finally {
        submit.disabled = false;
    }
}

function logout() {
    try { localStorage.removeItem('token'); } catch { /* ignore */ }
    fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
    setToken(null);
    showLogin();
}

// ── app ──────────────────────────────────────────────────────────────────────

// Phase-0 placeholder — the workbench (projects, tree, tabs, editor) replaces
// this in phase 1. Kept presentable so a signed-in user sees a real shell.
function renderWelcome() {
    els.content.innerHTML = `
        <div class="ed-welcome">
            <img src="/static/icons/editor-192.png" alt="" width="72" height="72" decoding="async">
            <h2>EthOS Code Editor</h2>
            <p>Zalogowano pomyślnie. Workbench — projekty, drzewo plików, edycja
               i git — jest w drodze (faza 1).</p>
        </div>`;
}

async function startApp() {
    renderWelcome();
}

// ── shell chrome: online/offline pill, install prompt, overflow menu ─────────

function updateNet() {
    if (els.net) els.net.hidden = navigator.onLine;
}

let deferredPrompt = null;
window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    deferredPrompt = event;
    if (els.install) els.install.hidden = false;
});
els.install?.addEventListener('click', async () => {
    if (!deferredPrompt) return;
    deferredPrompt.prompt();
    await deferredPrompt.userChoice.catch(() => { /* ignore */ });
    deferredPrompt = null;
    if (els.install) els.install.hidden = true;
});

function toggleMenu(show) {
    const open = show ?? els.menu.hidden;
    els.menu.hidden = !open;
    els.menuBtn?.setAttribute('aria-expanded', String(open));
}
els.menuBtn?.addEventListener('click', (event) => {
    event.stopPropagation();
    toggleMenu();
});
document.addEventListener('click', (event) => {
    if (!els.menu.hidden && !els.menu.contains(event.target)) toggleMenu(false);
});
els.menu?.addEventListener('click', (event) => {
    const action = event.target.closest('button')?.dataset.action;
    if (!action) return;
    toggleMenu(false);
    if (action === 'logout') logout();
    // 'projects' and the future workbench actions are wired in phase 1.
});

window.addEventListener('online', updateNet);
window.addEventListener('offline', updateNet);

// ── start ────────────────────────────────────────────────────────────────────

updateNet();
if (authed()) {
    showApp();
    startApp().catch((error) => {
        logError('Editor boot failed', errorText(error));
        showLogin(errorText(error));
    });
} else {
    showLogin();
    els.loginForm.addEventListener('submit', login);
}
