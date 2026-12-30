// EthOS NAS — Cloud Sync (rclone)
import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { showFormModal } from '../core/modal.js';
import { notify } from '../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { mountShell } from '../core/ui-shell.js';

let shell = null;
let schedules = [];

export async function renderCloudSyncPage(body) {
    if (!body) return;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'cloudsync',
        title: 'Cloud Sync',
        subtitle: 'rclone-based synchronisation with Google Drive / Dropbox / OneDrive / S3',
        icon: 'cloud',
        sections: [{ id: 'cloudsync', label: 'Schedules' }],
        rail: false,
        note: 'Credentials are stored in rclone config only.',
    });
    shell.view.innerHTML = `
        <div class="ui-toolbar">
            <span class="ui-tag" id="cloudsync-total-count" data-testid="cloudsync-total">Loading…</span>
            <div class="ui-row">
                <button class="ui-btn small" data-testid="cloudsync-refresh-btn">${uiIcon('refresh', ICON_SIZES.sm)} Refresh</button>
                <button class="ui-btn small primary" data-testid="cloudsync-add-btn">${uiIcon('plus', ICON_SIZES.sm)} Add schedule</button>
            </div>
        </div>
        <section class="ui-panel" style="min-height:180px;">
            <div class="ui-table-wrap">
                <table class="ui-table" data-testid="cloudsync-table">
                    <thead><tr><th>Name</th><th>Source</th><th>Remote</th><th>Direction</th><th>Schedule</th><th>Status</th><th class="actions">Actions</th></tr></thead>
                    <tbody id="cloudsyncContent" data-testid="cloudsync-content"><tr><td colspan="7">${skeletonRows(5)}</td></tr></tbody>
                </table>
            </div>
        </section>`;
    shell.view.querySelector('[data-testid="cloudsync-refresh-btn"]')?.addEventListener('click', () => loadSchedules());
    shell.view.querySelector('[data-testid="cloudsync-add-btn"]')?.addEventListener('click', () => openScheduleForm());
    shell.view.querySelector('#cloudsyncContent')?.addEventListener('click', (ev) => {
        const btn = ev.target.closest('[data-action]');
        if (!btn) return;
        const { id, action } = btn.dataset;
        if (action === 'run') runSchedule(id);
        else if (action === 'edit') openScheduleForm(id);
        else if (action === 'delete') deleteSchedule(id);
        else if (action === 'toggle') toggleSchedule(id);
    });
    await loadSchedules();
}

async function loadSchedules() {
    if (!shell) return;
    const content = shell.view.querySelector('#cloudsyncContent');
    if (!content) return;
    content.innerHTML = `<tr><td colspan="7">${skeletonRows(5)}</td></tr>`;
    try {
        const resp = await apiRequest('/api/cloud-sync/schedules');
        if (!shell.root.isConnected) return;
        schedules = resp.schedules || [];
        const total = shell.view.querySelector('#cloudsync-total-count');
        if (total) total.textContent = `${schedules.length} schedule(s)`;
        if (!schedules.length) {
            content.innerHTML = `<tr><td colspan="7">${emptyState({ icon: 'cloud', title: 'No cloud sync schedules', hint: 'Create a schedule to sync a local folder with a cloud remote.', action: { label: 'Add schedule', id: 'create', icon: 'plus' } })}</td></tr>`;
            wireStateActions(content, { create: () => openScheduleForm() });
            shell.setStatus('No schedules configured', 'warn');
            return;
        }
        content.innerHTML = schedules.map(s => {
            const safe = escapeAttr(s.id);
            const enabled = Boolean(s.enabled);
            return `<tr data-testid="cloudsync-row-${safe}">
                <td>${escapeHtml(s.name || '—')}</td>
                <td class="path">${escapeHtml(s.source || '—')}</td>
                <td>${escapeHtml(s.remote || '—')} / ${escapeHtml(s.remote_path || '—')}</td>
                <td>${escapeHtml(s.direction || '—')}</td>
                <td>${escapeHtml(s.cron || '—')}</td>
                <td><span class="ui-tag ${enabled ? 'is-ok' : 'is-warn'}">${enabled ? 'Active' : 'Disabled'}</span><div class="ui-muted" style="font-size:11px;">${escapeHtml(s.last_status || '—')}</div></td>
                <td class="actions"><div class="ui-row" style="justify-content:flex-end;">
                    <button class="ui-btn small" data-action="run" data-id="${safe}">Run</button>
                    <button class="ui-btn small" data-action="toggle" data-id="${safe}">${enabled ? 'Disable' : 'Enable'}</button>
                    <button class="ui-btn small" data-action="edit" data-id="${safe}">Edit</button>
                    <button class="ui-btn small danger" data-action="delete" data-id="${safe}">Delete</button>
                </div></td>
            </tr>`;
        }).join('');
        shell.setStatus(`${schedules.length} schedule(s) loaded`, 'ok');
    } catch (err) {
        if (!shell.root.isConnected) return;
        content.innerHTML = `<tr><td colspan="7">${errorState({ detail: err?.detail || err?.message || 'Unknown error' })}</td></tr>`;
        wireStateActions(content, { retry: () => loadSchedules() });
        shell.setStatus('Could not read cloud sync schedules', 'error');
        logError('Cloud Sync: list failed', err?.detail || err?.message);
    }
}

async function openScheduleForm(editId) {
    const existing = editId ? schedules.find(s => s.id === editId) : null;
    const values = await showFormModal({
        title: existing ? 'Edit cloud sync schedule' : 'Add cloud sync schedule',
        confirmLabel: existing ? 'Update' : 'Add',
        bodyHtml: `
            <div class="ui-fields">
                <div class="ui-field"><label>Name *</label><input name="name" class="ui-input" value="${escapeAttr(existing?.name || '')}"></div>
                <div class="ui-field"><label>Local source *</label><input name="source" class="ui-input mono" value="${escapeAttr(existing?.source || '')}"></div>
                <div class="ui-field"><label>Remote name *</label><input name="remote" class="ui-input mono" value="${escapeAttr(existing?.remote || '')}"></div>
                <div class="ui-field"><label>Remote path *</label><input name="remote_path" class="ui-input mono" value="${escapeAttr(existing?.remote_path || '')}"></div>
                <div class="ui-field"><label>Direction</label>
                    <select name="direction" class="ui-input" aria-label="Direction">
                        <option value="oneway_up" ${existing?.direction==='oneway_up'?'selected':''}>Upload</option>
                        <option value="oneway_down" ${existing?.direction==='oneway_down'?'selected':''}>Download</option>
                        <option value="twoway" ${existing?.direction==='twoway'?'selected':''}>Two-way sync</option>
                    </select>
                </div>
                <div class="ui-field"><label>Cron</label><input name="cron" class="ui-input mono" value="${escapeAttr(existing?.cron || '0 2 * * *')}"></div>
                <div class="ui-field"><label>Bandwidth limit</label><input name="bwlimit" class="ui-input mono" placeholder="e.g. 10M" value="${escapeAttr(existing?.bwlimit || '')}"></div>
                <div class="ui-field full"><label class="ui-check"><input type="checkbox" name="enabled" ${existing ? (existing.enabled ? 'checked' : '') : 'checked'}> Enabled</label></div>
            </div>`
    });
    if (!values) return;
    const payload = {
        name: String(values.name || '').trim(),
        source: String(values.source || '').trim(),
        remote: String(values.remote || '').trim(),
        remote_path: String(values.remote_path || '').trim(),
        direction: String(values.direction || 'oneway_up'),
        cron: String(values.cron || '0 2 * * *').trim(),
        enabled: Boolean(values.enabled),
        bwlimit: String(values.bwlimit || '').trim(),
    };
    if (!payload.name || !payload.source || !payload.remote || !payload.remote_path) {
        notify({ kind: 'error', message: 'All fields except bandwidth are required' });
        return;
    }
    try {
        if (existing) await apiRequest(`/api/cloud-sync/schedules/${encodeURIComponent(existing.id)}`, { method: 'PATCH', body: payload });
        else await apiRequest('/api/cloud-sync/schedules', { method: 'POST', body: payload });
        notify({ kind: 'success', message: existing ? 'Schedule updated' : 'Schedule added' });
        await loadSchedules();
    } catch (err) {
        logError('Cloud Sync: save failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not save' });
    }
}

async function runSchedule(id) {
    try {
        const res = await apiRequest(`/api/cloud-sync/schedules/${encodeURIComponent(id)}/run`, { method: 'POST' });
        notify({ kind: 'success', message: `Run started: ${res.result?.status || 'queued'}` });
        await loadSchedules();
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || err?.message });
    }
}

async function toggleSchedule(id) {
    const s = schedules.find(x => x.id === id);
    if (!s) return;
    try {
        await apiRequest(`/api/cloud-sync/schedules/${encodeURIComponent(id)}`, { method: 'PATCH', body: { enabled: !s.enabled } });
        notify({ kind: 'success', message: 'Schedule toggled' });
        await loadSchedules();
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || err?.message });
    }
}

async function deleteSchedule(id) {
    try {
        await apiRequest(`/api/cloud-sync/schedules/${encodeURIComponent(id)}`, { method: 'DELETE' });
        notify({ kind: 'success', message: 'Schedule deleted' });
        await loadSchedules();
    } catch (err) {
        notify({ kind: 'error', message: err?.detail || err?.message });
    }
}