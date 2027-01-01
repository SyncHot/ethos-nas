// EthOS NAS — Audit Log (single-pane shell)
// Security trail: who logged in / failed, deleted files, changed sharing.
// Admin-only backend (GET /api/audit); events are written by the services
// (auth, files, sharing) through backend/services/audit_service.py (#147).

import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { emptyState, errorState, resultCount, skeletonRows } from '../core/states.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';

const ACTIONS = [
    { id: '', label: 'All actions' },
    { id: 'login', label: 'Login' },
    { id: 'login_failed', label: 'Login failed' },
    { id: 'file_delete', label: 'File deleted' },
    { id: 'share_create', label: 'Share created' },
    { id: 'share_update', label: 'Share updated' },
    { id: 'share_revoke', label: 'Share revoked' },
];

const state = { user: '', action: '', q: '', events: null, total: 0 };

function _fmtTime(ts) {
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return escapeHtml(String(ts || ''));
    return escapeHtml(d.toLocaleString());
}

function _actionTag(action) {
    const known = ACTIONS.find((a) => a.id === action);
    const label = known && known.label ? known.label : action;
    const cls = action === 'login_failed' ? 'is-bad' : action === 'file_delete' || action === 'share_revoke' ? 'is-warn' : 'is-info';
    return `<span class="ui-tag ${cls}">${escapeHtml(label || '')}</span>`;
}

function renderTable() {
    const events = state.events || [];
    if (!events.length) {
        return emptyState({
            icon: 'folder',
            title: 'No audit events',
            hint: 'Logins, deletions and sharing changes will appear here.',
        });
    }
    const rows = events
        .map(
            (e) => `<tr>
                <td class="mono">${_fmtTime(e.ts)}</td>
                <td>${escapeHtml(e.user || '—')}</td>
                <td>${_actionTag(e.action)}</td>
                <td class="path mono" title="${escapeAttr(e.target || '')}">${escapeHtml(e.target || '—')}</td>
                <td>${escapeHtml(e.detail || '')}</td>
            </tr>`
        )
        .join('');
    return `<div class="ui-panel">
        <div class="ui-table-wrap">
        <table class="ui-table" data-testid="audit-table">
            <thead><tr><th>Time</th><th>User</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>
        </div>
    </div>`;
}

function _wireFilters(root) {
    const apply = () => {
        state.user = root.querySelector('[data-testid=audit-user-input]').value.trim();
        state.action = root.querySelector('[data-testid=audit-action-select]').value;
        state.q = root.querySelector('[data-testid=audit-q-input]').value.trim();
        load(root);
    };
    root.querySelector('[data-testid=audit-refresh-btn]').addEventListener('click', apply);
    for (const testid of ['audit-user-input', 'audit-q-input']) {
        root.querySelector(`[data-testid=${testid}]`).addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter') apply();
        });
    }
    root.querySelector('[data-testid=audit-action-select]').addEventListener('change', apply);
}

async function load(root) {
    const params = new URLSearchParams({ limit: '500' });
    if (state.user) params.set('user', state.user);
    if (state.action) params.set('action', state.action);
    if (state.q) params.set('q', state.q);
    root.querySelector('[data-testid=audit-results]').innerHTML = skeletonRows(6);
    shell.setStatus('Loading…');
    shell.setPill('starting', 'Loading…');
    try {
        const data = await apiRequest(`/api/audit?${params.toString()}`);
        state.events = data.events || [];
        state.total = data.total ?? state.events.length;
        root.querySelector('[data-testid=audit-results]').innerHTML = renderTable();
        root.querySelector('[data-testid=audit-count]').innerHTML = resultCount(state.events.length, state.total);
        shell.setStatus(`${state.total} event(s) recorded`);
        shell.setPill('ready', 'Ready');
    } catch (err) {
        const detail = err?.detail || err?.message || 'Unknown error';
        root.querySelector('[data-testid=audit-results]').innerHTML = errorState({ detail, retry: true });
        shell.setStatus('Could not load the audit log', 'error');
        shell.setPill('offline', 'Error');
        logError('Audit: could not load events', detail);
    }
}

let shell = null;

export async function renderAuditPage(body) {
    if (!body) return;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'audit',
        title: 'Audit Log',
        subtitle: 'Who logged in, deleted or shared what — and when.',
        icon: 'receipt',
        sections: [{ id: 'events', label: 'Events' }],
        rail: false,
        note: 'Events are kept for 90 days (max 5000). Admin-only.',
    });

    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <div class="ui-row" style="flex:1;">
                <input id="auditQ" class="ui-input" data-testid="audit-q-input" type="search" autocomplete="off"
                       placeholder="Search target or detail…" aria-label="Search audit events" value="${escapeAttr(state.q)}">
                <input id="auditUser" class="ui-input" data-testid="audit-user-input" type="search" autocomplete="off"
                       placeholder="User…" aria-label="Filter by user" value="${escapeAttr(state.user)}" style="width:140px;">
                <select id="auditAction" class="ui-select" data-testid="audit-action-select" aria-label="Filter by action" style="width:auto;">
                    ${ACTIONS.map((a) => `<option value="${escapeAttr(a.id)}"${state.action === a.id ? ' selected' : ''}>${escapeHtml(a.label)}</option>`).join('')}
                </select>
                <button id="auditRefresh" class="ui-btn primary" data-testid="audit-refresh-btn">${uiIcon('folder', ICON_SIZES.sm)} Apply</button>
            </div>
        </div>
        <div class="ui-toolbar"><span id="auditCount" data-testid="audit-count"></span></div>
        <div id="auditResults" data-testid="audit-results">${skeletonRows(6)}</div>`;

    _wireFilters(shell.view);
    shell.setActive('events');
    await load(shell.view);
}