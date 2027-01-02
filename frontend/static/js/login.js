// PAM login + first-run wizard bootstrap
(function() {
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
        fetch('/api/setup/status', { cache: 'no-store' })
            .then(res => res.ok ? res.json() : null)
            .then(state => { if (state && state.required) initWizard(state); })
            .catch(() => {});
    }

    const tr = (key, fallback, params = {}) => {
        try {
            const value = window.__ethosI18n?.t?.(key, params);
            return typeof value === 'string' && value !== key ? value : fallback;
        } catch { return fallback; }
    };
    const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));

    const steps = [
        { id: 'language', titleKey: 'login.wizard.step.language', title: 'Language', required: false },
        { id: 'network', titleKey: 'login.wizard.step.network', title: 'Network', required: false },
        { id: 'admin', titleKey: 'login.wizard.step.admin', title: 'Administrator', required: true },
        { id: 'shares', titleKey: 'login.wizard.step.shares', title: 'Shares', required: false },
        { id: 'updates', titleKey: 'login.wizard.step.updates', title: 'Updates', required: false }
    ];

    let stateInfo = null;
    let wizardState = {};
    let currentStep = 0;
    let wizardActive = false;

    window.addEventListener('ethos:i18n-ready', () => {
        if (!wizardActive) return;
        const subtitle = document.getElementById('loginSubtitle');
        if (subtitle) subtitle.textContent = tr('login.wizard.subtitle', 'First-run wizard');
        const summary = document.getElementById('wizardSummary');
        if (summary && summary.style.display === 'block') showSummary();
        else renderStep(currentStep);
    });

    function initWizard(state) {
        stateInfo = state;
        wizardActive = true;
        const panel = document.getElementById('setupPanel');
        const form = document.getElementById('loginForm');
        if (form) form.style.display = 'none';
        if (panel) panel.style.display = 'block';
        document.getElementById('loginSubtitle').textContent = tr('login.wizard.subtitle', 'First-run wizard');
        loadWizardState().then(() => {
            const saved = localStorage.getItem('wizardStep');
            currentStep = saved ? parseInt(saved,10) : 0;
            renderStep(currentStep);
        });
    }

    function loadWizardState() {
        return fetch('/api/setup/wizard-state').then(r => r.ok ? r.json() : { steps: {} })
            .then(data => { wizardState = data.steps || {}; });
    }

    function saveStep(stepId, payload) {
        return fetch('/api/setup/wizard-step', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ step: stepId, payload })
        }).then(r => r.ok ? r.json() : null);
    }

    function renderStep(idx) {
        currentStep = idx;
        localStorage.setItem('wizardStep', String(idx));
        const container = document.getElementById('wizardContainer');
        const title = document.getElementById('wizardTitle');
        const progress = document.getElementById('wizardProgress');
        const prevBtn = document.getElementById('wizardPrevBtn');
        const nextBtn = document.getElementById('wizardNextBtn');
        const skipBtn = document.getElementById('wizardSkipBtn');
        const summaryDiv = document.getElementById('wizardSummary');
        if (!container) return;
        const step = steps[idx];
        title.textContent = tr(step.titleKey, step.title);
        progress.textContent = tr('login.wizard.progress', `Step ${idx+1} of ${steps.length}`, { current: idx + 1, total: steps.length });
        prevBtn.disabled = idx === 0;
        skipBtn.style.display = step.required ? 'none' : '';
        summaryDiv.style.display = 'none';
        container.innerHTML = '';
        const payload = wizardState[step.id] || {};
        if (step.id === 'language') {
            const locales = window.__ethosI18n?.getAvailableLocales?.() || [
                { code: 'en', label: 'English' }, { code: 'pl', label: 'Polski' }
            ];
            const selected = payload.lang || window.__ethosI18n?.getLocale?.() || 'en';
            const options = locales.map((loc) =>
                `<option value="${esc(loc.code)}"${loc.code === selected ? ' selected' : ''}>${esc(loc.label)}</option>`
            ).join('');
            // pi-lens-ignore: no-inner-html-js -- options escape code/label via esc()
            container.innerHTML = `
                <label class="login-label">${esc(tr('login.wizard.choose_language', 'Choose language'))}</label>
                <select id="wLang" class="login-input">${options}</select>`;
        } else if (step.id === 'network') {
            // pi-lens-ignore: no-inner-html-js -- payload value escaped via esc()
            container.innerHTML = `
                <label class="login-label">${esc(tr('login.wizard.hostname', 'Hostname'))}</label>
                <input id="wHost" class="login-input" value="${esc(payload.hostname || '')}" placeholder="ethos-nas">
                <small class="setup-hint">${esc(tr('login.wizard.hostname_hint', 'A unique name on the local network is required'))}</small>`;
        } else if (step.id === 'admin') {
            const needsCode = stateInfo && stateInfo.code_required;
            // pi-lens-ignore: no-inner-html-js -- payload/state values escaped via esc()
            container.innerHTML = `
                ${needsCode ? `<div class="setup-field"><label class="login-label">${esc(tr('login.wizard.setup_code', 'Setup code'))}</label><input id="wCode" class="login-input" type="text" placeholder="ABCD-EFGH"></div>` : ''}
                <div class="setup-field"><label class="login-label">${esc(tr('login.wizard.username', 'Username'))}</label><input id="wUser" class="login-input" value="${esc(payload.username || stateInfo.user || '')}" placeholder="ethosadmin"></div>
                <div class="setup-field"><label class="login-label">${esc(tr('login.wizard.new_password', 'New password'))}</label><input id="wPass" class="login-input" type="password" placeholder="${esc(tr('login.wizard.password_placeholder', 'At least 10 characters'))}"></div>
                <div class="login-field-lg"><label class="login-label">${esc(tr('login.wizard.repeat_password', 'Repeat password'))}</label><input id="wConfirm" class="login-input" type="password"></div>`;
        } else if (step.id === 'shares') {
            // pi-lens-ignore: no-inner-html-js -- payload value escaped via esc()
            container.innerHTML = `
                <label class="login-label">${esc(tr('login.wizard.first_share', 'Name of the first share'))}</label>
                <input id="wShare" class="login-input" value="${esc(payload.name || '')}" placeholder="${esc(tr('login.wizard.share_placeholder', 'Share'))}">
                <small class="setup-hint">${esc(tr('login.wizard.optional', 'Optional'))}</small>`;
        } else if (step.id === 'updates') {
            // pi-lens-ignore: no-inner-html-js -- only static escaped labels + selected flags
            container.innerHTML = `
                <label class="login-label">${esc(tr('login.wizard.auto_updates', 'Automatic updates'))}</label>
                <select id="wUpdates" class="login-input">
                    <option value="auto" ${payload.mode==='auto'?'selected':''}>${esc(tr('login.wizard.updates_auto', 'Automatically'))}</option>
                    <option value="manual" ${payload.mode==='manual'?'selected':''}>${esc(tr('login.wizard.updates_manual', 'Manually'))}</option>
                    <option value="off" ${payload.mode==='off'?'selected':''}>${esc(tr('login.wizard.updates_off', 'Disabled'))}</option>
                </select>`;
        }
        // bind next/prev
        nextBtn.onclick = () => handleNext();
        prevBtn.onclick = () => { if (idx>0) renderStep(idx-1); };
        skipBtn.onclick = () => { if (!step.required) { saveStep(step.id, {}); renderStep(idx+1); } };
    }

    function handleNext() {
        const step = steps[currentStep];
        let payload = {};
        let valid = true;
        if (step.id === 'language') {
            const v = document.getElementById('wLang').value;
            if (!v) valid = false;
            payload.lang = v;
        } else if (step.id === 'network') {
            const v = document.getElementById('wHost').value.trim();
            if (v && !/^[a-z0-9\-]{1,63}$/i.test(v)) valid = false;
            payload.hostname = v;
        } else if (step.id === 'admin') {
            const code = document.getElementById('wCode')?.value.trim() || '';
            const user = document.getElementById('wUser').value.trim();
            const pass = document.getElementById('wPass').value;
            const conf = document.getElementById('wConfirm').value;
            if (!user || !/^[a-z_][a-z0-9_-]{0,31}$/.test(user)) { setupFail(tr('login.wizard.invalid_username', 'Invalid username')); valid=false; }
            else if (pass.length < 10) { setupFail(tr('login.wizard.password_min', 'Use at least 10 characters')); valid=false; }
            else if (pass !== conf) { setupFail(tr('login.wizard.password_mismatch', 'Passwords do not match')); valid=false; }
            if (valid) {
                payload.username = user;
                payload.password = pass;
                payload.code = code;
                // attempt claim
                submitAdminClaim(user, pass, code, payload);
                return;
            }
        } else if (step.id === 'shares') {
            payload.name = document.getElementById('wShare').value.trim();
        } else if (step.id === 'updates') {
            payload.mode = document.getElementById('wUpdates').value;
        }
        if (!valid) return;
        saveStep(step.id, payload).then(() => {
            if (currentStep < steps.length - 1) renderStep(currentStep+1);
            else showSummary();
        });
    }

    function showSummary() {
        const container = document.getElementById('wizardContainer');
        const summary = document.getElementById('wizardSummary');
        const nextBtn = document.getElementById('wizardNextBtn');
        const prevBtn = document.getElementById('wizardPrevBtn');
        const skipBtn = document.getElementById('wizardSkipBtn');
        if (container) container.style.display = 'none';
        if (nextBtn) nextBtn.style.display = 'none';
        if (prevBtn) prevBtn.style.display = 'none';
        if (skipBtn) skipBtn.style.display = 'none';
        const lines = [];
        for (const s of steps) {
            const p = wizardState[s.id] || {};
            lines.push(`<strong>${esc(tr(s.titleKey, s.title))}:</strong> ${esc(JSON.stringify(p))}`);
        }
        // pi-lens-ignore: no-inner-html-js -- every title/payload escaped via esc()
        summary.innerHTML = `<h3>${esc(tr('login.wizard.summary', 'Summary'))}</h3>${lines.map(l=>`<p>${l}</p>`).join('')}<button id="wizardFinishBtn" class="login-submit">${esc(tr('login.wizard.finish', 'Finish'))}</button>`;
        summary.style.display = 'block';
        document.getElementById('wizardFinishBtn').onclick = () => {
            localStorage.removeItem('wizardStep');
            // final claim if not done
            window.location.reload();
        };
    }

    function submitAdminClaim(user, pass, code, payload) {
        const errEl = document.getElementById('loginError');
        if (errEl) errEl.textContent = '';
        fetch('/api/setup/claim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ code, password: pass, username: user })
        }).then(res => res.json().then(d => ({ status: res.status, data: d })))
        .then(result => {
            if (result.status === 200 && result.data && result.data.token) {
                localStorage.setItem('token', result.data.token);
                window.location.reload();
            } else {
                setupFail(result.data?.detail || tr('login.wizard.setup_failed', 'Setup failed'));
            }
        }).catch(() => setupFail(tr('login.wizard.connection_failed', 'Connection failed')));
    }

    function setupFail(message) {
        const err = document.getElementById('loginError');
        if (err) { err.textContent = '❌ '+message; }
    }

    document.getElementById('setupShowLogin').addEventListener('click', (e) => {
        e.preventDefault();
        const panel = document.getElementById('setupPanel');
        const form = document.getElementById('loginForm');
        if (panel) panel.style.display = 'none';
        if (form) form.style.display = 'block';
    });

    // login flow unchanged
    function submitLogin() {
        const u = document.getElementById('loginUsername').value.trim();
        const p = document.getElementById('loginPassword').value;
        const totp = document.getElementById('loginTotp')?.value.trim() || '';
        fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: u, password: p, totp })
        }).then(res => res.json().then(d => ({ status: res.status, data: d })))
        .then(r => {
            if (r.status === 200) { localStorage.setItem('token', r.data.token); window.location.reload(); }
            else { const err = document.getElementById('loginError'); if (err) err.textContent = '❌ '+ (r.data.detail||tr('login.invalid', 'Invalid')); }
        });
    }
    document.getElementById('loginSubmitBtn')?.addEventListener('click', submitLogin);
    document.getElementById('loginForm')?.addEventListener('keydown', e => { if (e.key==='Enter'){ e.preventDefault(); submitLogin(); }});
})();