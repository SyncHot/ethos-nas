import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { emptyState, errorState, skeletonRows } from '../core/states.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';

let shell = null;
let state = { checks: [], score: 0, lastScan: null };

function _statusTag(passed) {
    return passed
        ? '<span class="ui-tag is-ok">PASS</span>'
        : '<span class="ui-tag is-bad">FAIL</span>';
}

function renderList() {
    if (!state.checks.length) {
        return emptyState({ icon: 'shield', title: 'No checks', hint: 'Run a scan to see security posture.' });
    }
    const rows = state.checks.map(chk => {
        const passed = !!chk.passed;
        return `<section class="ui-panel" data-testid="advisor-check-${escapeAttr(chk.id)}">
            <div class="ui-toolbar">
                <h3>${escapeHtml(chk.title)}</h3>
                ${_statusTag(passed)}
                ${chk.fixable ? `<button class="ui-btn small primary" data-action="fix" data-check-id="${escapeAttr(chk.id)}">${uiIcon('wrench', ICON_SIZES.sm)} Fix</button>` : ''}
            </div>
            <div class="ui-panel-body">
                <p class="ui-muted">${escapeHtml(chk.description)}</p>
                <div class="ui-kv">
                    <div><strong>Category</strong><span>${escapeHtml(chk.category)}</span></div>
                    <div><strong>Weight</strong><span>${chk.weight}</span></div>
                    <div><strong>Details</strong><span>${escapeHtml(chk.details)}</span></div>
                </div>
            </div>
        </section>`;
    }).join('');
    return `<div class="ui-grid">${rows}</div>`;
}

async function load() {
    shell.view.querySelector('[data-testid=advisor-results]').innerHTML = skeletonRows(6);
    shell.setStatus('Loading…');
    try {
        const data = await apiRequest('/api/security/advisor/checks');
        state.checks = data.checks || [];
        state.score = data.score || 0;
        state.lastScan = data.last_scan;
        shell.view.querySelector('[data-testid=advisor-results]').innerHTML = renderList();
        shell.setStatus(`Score ${state.score}/100 · Last scan ${state.lastScan || 'never'}`);
        shell.setPill('ready', `Score ${state.score}`);
    } catch (err) {
        shell.view.querySelector('[data-testid=advisor-results]').innerHTML = errorState({ detail: err?.detail || err?.message || 'Unknown error', retry: true });
        shell.setStatus('Could not load advisor', 'error');
        shell.setPill('offline', 'Error');
        logError('Security Advisor: load failed', err?.detail || err?.message);
    }
}

function _wire(root) {
    root.querySelector('[data-testid=advisor-rescan-btn]')?.addEventListener('click', async () => {
        try {
            await apiRequest('/api/security/advisor/rescan', { method: 'POST' });
            await load();
        } catch (e) { logError('Rescan failed', e); }
    });
    root.querySelector('[data-testid=advisor-export-btn]')?.addEventListener('click', async () => {
        try {
            const data = await apiRequest('/api/security/advisor/report');
            const blob = new Blob([data.report], { type: 'text/plain' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `security-advisor-report-${new Date().toISOString().slice(0,10)}.txt`;
            a.click();
            URL.revokeObjectURL(url);
        } catch (e) { logError('Export failed', e); }
    });
    root.addEventListener('click', async (e) => {
        const btn = e.target.closest('[data-action="fix"]');
        if (!btn) return;
        const checkId = btn.dataset.checkId;
        try {
            await apiRequest(`/api/security/advisor/checks/${checkId}/fix`, { method: 'POST' });
            await load();
        } catch (err) {
            logError(`Fix ${checkId} failed`, err?.detail || err?.message);
        }
    });
}

export async function renderSecurityAdvisorPage(body) {
    if (!body) return;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'advisor',
        title: 'Security Advisor',
        subtitle: 'Scored security checklist with one-click fixes.',
        icon: 'shield',
        sections: [{ id: 'checks', label: 'Checks' }],
        note: 'Score reflects passed checks weighted by importance.',
    });
    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <button class="ui-btn primary" data-testid="advisor-rescan-btn">${uiIcon('refresh', ICON_SIZES.sm)} Rescan</button>
            <button class="ui-btn" data-testid="advisor-export-btn">${uiIcon('download', ICON_SIZES.sm)} Export report</button>
        </div>
        <div class="ui-toolbar"><span data-testid="advisor-score">Score ${state.score}/100</span></div>
        <div id="advisorResults" data-testid="advisor-results">${skeletonRows(6)}</div>
    `;
    _wire(shell.view);
    shell.setActive('checks');
    await load();
}