// PAM login + first-run setup bootstrap — extracted from the inline block in
// index.html (#232, final slice of the #34 split). Plain non-module script
// (pre-auth: it cannot import core modules), same load position as the old
// inline copy: end of <body>, before app.js. Styles live in css/login.css.
(function() {
    // Show login overlay on page load if no valid token
    function isAuthed() {
        try {
            const t = localStorage.getItem('token') || '';
            if (!t) return false;
            const p = t.split('.')[1];
            let pad = p;
            while (pad.length % 4) pad += '=';
            const d = JSON.parse(atob(pad.replace(/-/g, '+').replace(/_/g, '/')));
            return !!(d && d.exp && d.exp > Date.now() / 1000);
        } catch { return false; }
    }

    if (isAuthed()) {
        const overlay = document.getElementById('loginOverlay');
        if (overlay) overlay.style.display = 'none';
    } else {
        document.getElementById('loginOverlay').style.display = 'flex';
        // A flashed appliance boots with a pending setup state: ask the
        // server (public endpoint, no secrets) and show the claim form
        // instead of the login form.
        fetch('/api/setup/status', { cache: 'no-store' })
            .then((res) => (res.ok ? res.json() : null))
            .then((state) => { if (state && state.required) showSetup(state); })
            .catch(() => { /* older server or offline: keep the login form */ });
    }

    function showSetup(state) {
        const form = document.getElementById('loginForm');
        const panel = document.getElementById('setupPanel');
        if (!form || !panel) return;
        form.style.display = 'none';
        panel.style.display = 'block';
        // On the appliance's own network the code is unnecessary: the
        // person who flashed it is already there. It is only demanded
        // when the request arrives through a proxy or from outside.
        const needsCode = state.code_required !== false;
        panel.dataset.noCode = needsCode ? '' : '1';
        const codeField = panel.querySelector('[data-setup-code-field]');
        if (codeField) codeField.style.display = needsCode ? '' : 'none';
        const intro = panel.querySelector('[data-setup-intro]');
        if (intro && !needsCode) {
            // The username field sits right below; naming one account
            // here would read as if it were fixed.
            intro.textContent = 'This appliance has not been set up yet. '
                + 'Choose the admin username and password.';
        }
        const subtitle = document.getElementById('loginSubtitle');
        if (subtitle) subtitle.textContent = 'First-run setup';
        const user = document.getElementById('setupUser');
        if (user && state.user) user.textContent = state.user;
        const nameEl = document.getElementById('setupUsername');
        if (nameEl) nameEl.value = state.user || '';
        const focusEl = needsCode ? document.getElementById('setupCode')
                                : document.getElementById('setupPassword');
        if (focusEl) focusEl.focus();
    }

    function showLoginForm() {
        const form = document.getElementById('loginForm');
        const panel = document.getElementById('setupPanel');
        if (panel) panel.style.display = 'none';
        if (form) form.style.display = 'block';
        const subtitle = document.getElementById('loginSubtitle');
        if (subtitle) subtitle.textContent = 'Sign in with your Linux credentials';
        const user = document.getElementById('loginUsername');
        if (user) user.focus();
    }

    function setupFail(message) {
        const errorEl = document.getElementById('loginError');
        if (!errorEl) return;
        errorEl.textContent = `❌ ${message}`;
        errorEl.classList.remove('login-error-shake');
        void errorEl.offsetWidth;
        errorEl.classList.add('login-error-shake');
    }

    function submitSetup() {
        const codeEl = document.getElementById('setupCode');
        const pwEl = document.getElementById('setupPassword');
        const confirmEl = document.getElementById('setupConfirm');
        const errorEl = document.getElementById('loginError');
        const btn = document.getElementById('setupSubmitBtn');
        const btnText = document.getElementById('setupBtnText');
        const code = (codeEl ? codeEl.value : '').trim();
        const usernameEl = document.getElementById('setupUsername');
        const username = (usernameEl ? usernameEl.value : '').trim();
        const password = pwEl ? pwEl.value : '';
        const confirm = confirmEl ? confirmEl.value : '';
        const panel = document.getElementById('setupPanel');
        const needsCode = !(panel && panel.dataset.noCode);

        if (errorEl) { errorEl.textContent = ''; errorEl.classList.remove('login-error-shake'); }
        if (needsCode && !code) { setupFail('Enter the setup code shown on the appliance screen'); return; }
        if (username && !/^[a-z_][a-z0-9_-]{0,31}$/.test(username)) {
            setupFail('Usernames use lowercase letters, digits, - and _');
            return;
        }
        if (password.length < 10) { setupFail('Use at least 10 characters'); return; }
        if (password !== confirm) { setupFail('The two passwords do not match'); return; }

        if (btn) btn.disabled = true;
        if (btnText) btnText.textContent = 'Setting up…';

        fetch('/api/setup/claim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ code, password, username }),
        })
            .then((res) => res.json().then((d) => ({ status: res.status, data: d })))
            .then((result) => {
                if (result.status === 200 && result.data && result.data.token) {
                    localStorage.setItem('token', result.data.token);
                    window.location.reload();
                    return;
                }
                const detail = (result.data && result.data.detail) || 'Setup failed';
                setupFail(detail);
                if (pwEl) { pwEl.value = ''; pwEl.focus(); }
                if (confirmEl) confirmEl.value = '';
            })
            .catch(() => {
                setupFail('Connection failed. Is the server running?');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
                if (btnText) btnText.textContent = 'Set up this appliance';
            });
    }

    document.getElementById('setupSubmitBtn')?.addEventListener('click', submitSetup);
    document.getElementById('setupShowLogin')?.addEventListener('click', (e) => {
        e.preventDefault();
        showLoginForm();
    });
    for (const id of ['setupCode', 'setupPassword', 'setupConfirm']) {
        document.getElementById(id)?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); submitSetup(); }
        });
    }

    // Wire up form submission
    function submitLogin() {
        const usernameEl = document.getElementById('loginUsername');
        const passwordEl = document.getElementById('loginPassword');
        const totpEl = document.getElementById('loginTotp');
        const errorEl = document.getElementById('loginError');
        const btn = document.getElementById('loginSubmitBtn');
        const btnText = document.getElementById('loginBtnText');
        const spinner = document.getElementById('loginBtnSpinner');

        if (errorEl) { errorEl.textContent = ''; errorEl.classList.remove('login-error-shake'); }
        if (btn) { btn.disabled = true; }
        if (btnText) btnText.textContent = 'Signing in...';
        if (spinner) spinner.style.display = 'inline-block';

        fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: usernameEl.value.trim(), password: passwordEl.value, totp: totpEl ? totpEl.value.trim() : '' }),
        })
            .then((res) => res.json().then((d) => ({ status: res.status, data: d })))
            .then((result) => {
                if (result.status === 200) {
                    localStorage.setItem('token', result.data.token);
                    document.getElementById('loginOverlay').style.display = 'none';
                    window.location.reload();
                } else {
                    const msg = result.data.detail || 'Invalid credentials';
                    if (errorEl) { errorEl.textContent = `❌ ${msg}`; void errorEl.offsetWidth; errorEl.classList.add('login-error-shake'); }
                    // #188: password accepted, second factor missing — reveal
                    // the TOTP field and keep the credentials in place.
                    if (result.data && result.data.totp_required) {
                        const totpRow = document.getElementById('loginTotpRow');
                        if (totpRow) totpRow.style.display = 'block';
                        if (totpEl) { totpEl.value = ''; totpEl.focus(); }
                    } else if (passwordEl) {
                        passwordEl.value = '';
                        passwordEl.focus();
                    }
                }
            })
            .catch(() => {
                const errorEl2 = document.getElementById('loginError');
                if (errorEl2) { errorEl2.textContent = '⚠️ Connection failed. Is the server running?'; }
            })
            .finally(() => {
                if (btn) { btn.disabled = false; }
                if (btnText) btnText.textContent = 'Sign in';
                if (spinner) spinner.style.display = 'none';
            });
    }

    // The form's onsubmit="return false;" attribute moved here (#232):
    // submission is handled by the click/Enter listeners below.
    document.getElementById('loginForm')?.addEventListener('submit', (e) => {
        e.preventDefault();
        return false;
    });
    document.getElementById('loginSubmitBtn')?.addEventListener('click', submitLogin);
    document.getElementById('loginForm')?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitLogin(); }
    });

    // NOTE: the old inline copy also defined an escapeHtml() helper that was
    // never called from this IIFE (dead code); core/utils.js owns the real
    // implementation (tests/test_frontend_escaping.py). Dropped in #232.
})();
