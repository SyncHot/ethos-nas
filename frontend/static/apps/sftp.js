// EthOS NAS — SFTP Management (single-pane shell)
// Chroot users, keys and audit sessions. Admin-only.

import { escapeHtml, escapeAttr } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { mountShell } from '../core/ui-shell.js';
import { logError } from '../core/logger.js';
import { notify } from '../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { showConfirm } from '../core/modal.js';
import { skeletonRows, emptyState, errorState, resultCount } from '../core/states.js';

const state = { users: [], audit: [] };

let shell = null;

function _fmtTime(ts) {
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return escapeHtml(String(ts || ''));
    return escapeHtml(d.toLocaleString());
}

function renderUsersTable(users) {
    if (!users.length) {
        return emptyState({
            icon: 'folder',
            title: 'No SFTP users',
            hint: 'Create a user to allow chroot SFTP access.',
        });
    }
    const rows = users.map(u => `
        <tr data-testid="sftp-user-${escapeAttr(u.username)}">
            <td class="mono">${escapeHtml(u.username)}</td>
            <td class="path mono" title="${escapeAttr(u.chroot_path)}">${escapeHtml(u.chroot_path)}</td>
            <td><span class="ui-tag ${u.enabled ? 'is-info' : 'is-warn'}">${escapeHtml(u.enabled ? 'enabled' : 'disabled')}</span></td>
            <td>${escapeHtml(String(u.keys?.length || 0))}</td>
            <td class="actions">
                <button class="ui-btn small" data-testid="sftp-enable-${escapeAttr(u.username)}" title="${u.enabled ? 'Disable' : 'Enable'} user">${uiIcon('power', ICON_SIZES.sm)}</button>
                <button class="ui-btn small" data-testid="sftp-keys-${escapeAttr(u.username)}" title="Manage keys">${uiIcon('key', ICON_SIZES.sm)}</button>
                <button class="ui-btn small" data-testid="sftp-delete-${escapeAttr(u.username)}" title="Delete user">${uiIcon('trash', ICON_SIZES.sm)}</button>
            </td>
        </tr>`).join('');
    return `<div class="ui-panel">
        <div class="ui-table-wrap">
            <table class="ui-table" data-testid="sftp-users-table">
                <thead><tr><th>Username</th><th>Chroot</th><th>Status</th><th>Keys</th><th></th></tr></thead>
                <tbody>${rows}</tbody>
            </table>
        </div>
    </div>`;
}

function renderAuditTable(events) {
    if (!events.length) {
        return emptyState({
            icon: 'receipt',
            title: 'No SFTP audit events',
            hint: 'Actions such as user creation, key changes and enable/disable will appear here.',
        });
    }
    const rows = events.map(e => `
        <tr>
            <td class="mono">${_fmtTime(e.ts)}</td>
            <td>${escapeHtml(e.user || '—')}</td>
            <td><span class="ui-tag is-info">${escapeHtml(e.action)}</span></td>
            <td class="mono">${escapeHtml(e.target || '—')}</td>
            <td>${escapeHtml(e.detail || '')}</td>
        </tr>`).join('');
    return `<div class="ui-panel">
        <div class="ui-table-wrap">
            <table class="ui-table" data-testid="sftp-audit-table">
                <thead><tr><th>Time</th><th>User</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead>
                <tbody>${rows}</tbody>
            </table>
        </div>
    </div>`;
}

async function loadUsers(root) {
    root.querySelector('[data-testid=sftp-users-results]').innerHTML = skeletonRows(5);
    try {
        const data = await apiRequest('/api/sftp/users');
        state.users = data.users || [];
        root.querySelector('[data-testid=sftp-users-results]').innerHTML = renderUsersTable(state.users);
        root.querySelector('[data-testid=sftp-users-count]').innerHTML = resultCount(state.users.length, data.total ?? state.users.length);
        shell.setStatus(`${state.users.length} SFTP user(s)`);
        shell.setPill('ready', 'Ready');
        _wireUserActions(root);
    } catch (err) {
        const detail = err?.detail || err?.message || 'Unknown error';
        root.querySelector('[data-testid=sftp-users-results]').innerHTML = errorState({ detail, retry: true });
        shell.setStatus('Could not load SFTP users', 'error');
        shell.setPill('offline', 'Error');
        logError('SFTP: could not load users', detail);
    }
}

async function loadAudit(root) {
    root.querySelector('[data-testid=sftp-audit-results]').innerHTML = skeletonRows(5);
    try {
        const data = await apiRequest('/api/sftp/audit?limit=200');
        state.audit = data.events || [];
        root.querySelector('[data-testid=sftp-audit-results]').innerHTML = renderAuditTable(state.audit);
        root.querySelector('[data-testid=sftp-audit-count]').innerHTML = resultCount(state.audit.length, data.total ?? state.audit.length);
    } catch (err) {
        const detail = err?.detail || err?.message || 'Unknown error';
        root.querySelector('[data-testid=sftp-audit-results]').innerHTML = errorState({ detail, retry: false });
        logError('SFTP: could not load audit', detail);
    }
}

function _wireUserActions(root) {
    root.querySelectorAll('[data-testid^=sftp-enable-]').forEach(btn => {
        btn.addEventListener('click', async () => {
            const username = btn.getAttribute('data-testid').replace('sftp-enable-', '');
            const user = state.users.find(u => u.username === username);
            if (!user) return;
            const enable = !user.enabled;
            try {
                await apiRequest(`/api/sftp/users/${encodeURIComponent(username)}/enable`, { method: 'POST', body: { enabled: enable } });
                notify({ kind: 'success', title: 'SFTP user updated', message: `${username} is now ${enable ? 'enabled' : 'disabled'}` });
                await loadUsers(root);
            } catch (err) {
                logError('SFTP: enable failed', err);
                notify({ kind: 'error', title: 'Enable failed', message: err?.detail || String(err) });
            }
        });
    });
    root.querySelectorAll('[data-testid^=sftp-delete-]').forEach(btn => {
        btn.addEventListener('click', async () => {
            const username = btn.getAttribute('data-testid').replace('sftp-delete-', '');
            const ok = await showConfirm({ title: 'Delete SFTP user', message: `Remove user ${username}? This cannot be undone.` });
            if (!ok) return;
            try {
                await apiRequest(`/api/sftp/users/${encodeURIComponent(username)}`, { method: 'DELETE' });
                notify({ kind: 'success', title: 'SFTP user deleted', message: username });
                await loadUsers(root);
            } catch (err) {
                logError('SFTP: delete failed', err);
                notify({ kind: 'error', title: 'Delete failed', message: err?.detail || String(err) });
            }
        });
    });
    root.querySelectorAll('[data-testid^=sftp-keys-]').forEach(btn => {
        btn.addEventListener('click', async () => {
            const username = btn.getAttribute('data-testid').replace('sftp-keys-', '');
            const user = state.users.find(u => u.username === username);
            if (!user) return;
            const key = prompt(`Add SSH public key for ${username}:`);
            if (!key) return;
            try {
                await apiRequest(`/api/sftp/users/${encodeURIComponent(username)}/keys`, { method: 'POST', body: { public_key: key } });
                notify({ kind: 'success', title: 'Key added', message: `Public key added for ${username}` });
                await loadUsers(root);
            } catch (err) {
                logError('SFTP: add key failed', err);
                notify({ kind: 'error', title: 'Add key failed', message: err?.detail || String(err) });
            }
        });
    });
}

async function _handleCreate(e, root) {
    e.preventDefault();
    const username = root.querySelector('[data-testid=sftp-username]').value.trim();
    const chroot = root.querySelector('[data-testid=sftp-chroot]').value.trim();
    if (!username || !chroot) {
        notify({ kind: 'warn', title: 'Validation', message: 'Username and chroot path are required.' });
        return;
    }
    try {
        await apiRequest('/api/sftp/users', { method: 'POST', body: { username, chroot_path: chroot, enabled: true } });
        notify({ kind: 'success', title: 'SFTP user created', message: username });
        root.querySelector('[data-testid=sftp-username]').value = '';
        root.querySelector('[data-testid=sftp-chroot]').value = '';
        await loadUsers(root);
    } catch (err) {
        logError('SFTP: create failed', err);
        notify({ kind: 'error', title: 'Create failed', message: err?.detail || String(err) });
    }
}

export async function renderSftpPage(body) {
    if (!body) return;
    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'sftp',
        title: 'SFTP Management',
        subtitle: 'Chroot users, keys and audit sessions.',
        icon: 'key',
        sections: [{ id: 'users', label: 'Users' }],
        rail: false,
        note: 'Admin only. Changes are audited.',
    });

    shell.view.innerHTML = `
        <div class="ui-panel">
            <div class="ui-toolbar">
                <h3>Create SFTP user</h3>
            </div>
            <form data-testid="sftp-create-form" class="ui-fields">
                <div class="ui-field">
                    <label>Username</label>
                    <input class="ui-input" data-testid="sftp-username" type="text" autocomplete="off" required aria-label="SFTP username">
                </div>
                <div class="ui-field">
                    <label>Chroot path</label>
                    <input class="ui-input" data-testid="sftp-chroot" type="text" autocomplete="off" required aria-label="Chroot path" placeholder="/home/username">
                </div>
                <div class="ui-row" style="justify-content:flex-end;">
                    <button class="ui-btn primary" type="submit">${uiIcon('plus', ICON_SIZES.sm)} Create</button>
                </div>
            </form>
        </div>

        <div class="ui-panel">
            <div class="ui-toolbar">
                <h3>SFTP users</h3>
                <span id="sftpUsersCount" data-testid="sftp-users-count"></span>
            </div>
            <div id="sftpUsersResults" data-testid="sftp-users-results">${skeletonRows(5)}</div>
        </div>

        <div class="ui-panel">
            <div class="ui-toolbar">
                <h3>Audit sessions</h3>
                <span id="sftpAuditCount" data-testid="sftp-audit-count"></span>
            </div>
            <div id="sftpAuditResults" data-testid="sftp-audit-results">${skeletonRows(5)}</div>
        </div>
    `;

    shell.view.querySelector('[data-testid=sftp-create-form]').addEventListener('submit', (e) => _handleCreate(e, shell.view));
    shell.setActive('users');
    shell.setStatus('Loading…');
    shell.setPill('starting', 'Loading…');
    await Promise.all([loadUsers(shell.view), loadAudit(shell.view)]);
}