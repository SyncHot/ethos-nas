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

    const steps = [
        { id: 'language', title: 'Język / Language', required: false },
        { id: 'network', title: 'Sieć / Network', required: false },
        { id: 'admin', title: 'Admin / Administrator', required: true },
        { id: 'shares', title: 'Udziały / Shares', required: false },
        { id: 'updates', title: 'Aktualizacje / Updates', required: false }
    ];

    let stateInfo = null;
    let wizardState = {};
    let currentStep = 0;

    function initWizard(state) {
        stateInfo = state;
        const panel = document.getElementById('setupPanel');
        const form = document.getElementById('loginForm');
        if (form) form.style.display = 'none';
        if (panel) panel.style.display = 'block';
        document.getElementById('loginSubtitle').textContent = 'First-run wizard';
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
        title.textContent = step.title;
        progress.textContent = `Krok ${idx+1} z ${steps.length}`;
        prevBtn.disabled = idx === 0;
        skipBtn.style.display = step.required ? 'none' : '';
        summaryDiv.style.display = 'none';
        container.innerHTML = '';
        const payload = wizardState[step.id] || {};
        if (step.id === 'language') {
            container.innerHTML = `
                <label class="login-label">Wybierz język</label>
                <select id="wLang" class="login-input">
                    <option value="pl" ${payload.lang==='pl'?'selected':''}>Polski</option>
                    <option value="en" ${payload.lang==='en'?'selected':''}>English</option>
                    <option value="de" ${payload.lang==='de'?'selected':''}>Deutsch</option>
                </select>`;
        } else if (step.id === 'network') {
            container.innerHTML = `
                <label class="login-label">Nazwa hosta</label>
                <input id="wHost" class="login-input" value="${payload.hostname||''}" placeholder="ethos-nas">
                <small class="setup-hint">Wymagana unikalna nazwa w sieci lokalnej</small>`;
        } else if (step.id === 'admin') {
            const needsCode = stateInfo && stateInfo.code_required;
            container.innerHTML = `
                ${needsCode ? `<div class="setup-field"><label class="login-label">Setup code</label><input id="wCode" class="login-input" type="text" placeholder="ABCD-EFGH"></div>` : ''}
                <div class="setup-field"><label class="login-label">Username</label><input id="wUser" class="login-input" value="${payload.username||stateInfo.user||''}" placeholder="ethosadmin"></div>
                <div class="setup-field"><label class="login-label">New password</label><input id="wPass" class="login-input" type="password" placeholder="At least 10 characters"></div>
                <div class="login-field-lg"><label class="login-label">Repeat password</label><input id="wConfirm" class="login-input" type="password"></div>`;
        } else if (step.id === 'shares') {
            container.innerHTML = `
                <label class="login-label">Nazwa pierwszego udziału</label>
                <input id="wShare" class="login-input" value="${payload.name||''}" placeholder="Share">
                <small class="setup-hint">Można pominąć</small>`;
        } else if (step.id === 'updates') {
            container.innerHTML = `
                <label class="login-label">Automatyczne aktualizacje</label>
                <select id="wUpdates" class="login-input">
                    <option value="auto" ${payload.mode==='auto'?'selected':''}>Automatycznie</option>
                    <option value="manual" ${payload.mode==='manual'?'selected':''}>Ręcznie</option>
                    <option value="off" ${payload.mode==='off'?'selected':''}>Wyłączone</option>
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
            if (!user || !/^[a-z_][a-z0-9_-]{0,31}$/.test(user)) { setupFail('Invalid username'); valid=false; }
            else if (pass.length < 10) { setupFail('Use at least 10 characters'); valid=false; }
            else if (pass !== conf) { setupFail('Passwords do not match'); valid=false; }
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
            lines.push(`<strong>${s.title}:</strong> ${JSON.stringify(p)}`);
        }
        summary.innerHTML = `<h3>Podsumowanie</h3>${lines.map(l=>`<p>${l}</p>`).join('')}<button id="wizardFinishBtn" class="login-submit">Zakończ</button>`;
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
                setupFail(result.data?.detail || 'Setup failed');
            }
        }).catch(() => setupFail('Connection failed'));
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
            else { const err = document.getElementById('loginError'); if (err) err.textContent = '❌ '+ (r.data.detail||'Invalid'); }
        });
    }
    document.getElementById('loginSubmitBtn')?.addEventListener('click', submitLogin);
    document.getElementById('loginForm')?.addEventListener('keydown', e => { if (e.key==='Enter'){ e.preventDefault(); submitLogin(); }});
})();