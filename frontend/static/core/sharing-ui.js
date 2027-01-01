// EthOS NAS — shared rendering for user-to-user grants.
//
// Used by the Sharing app and Settings → Sharing so both show the same tables,
// labels and empty states. No local styles, no client-side permission logic:
// the server already filtered incoming/outgoing grants for the caller.

import { apiRequest } from './api.js';
import { openPathInFiles } from './app-links.js';
import { emptyState } from './states.js';
import { escapeAttr, escapeHtml } from './utils.js';

export const KIND_META = {
    path: { label: 'File / folder', app: 'Files', appId: 'files' },
    album: { label: 'Photo album', app: 'Photos', appId: 'gallery' },
    playlist: { label: 'Playlist', app: 'Music', appId: 'music' },
};

export function kindMeta(kind) {
    return KIND_META[kind] || { label: kind || 'Item', app: 'App', appId: '' };
}

export function formatWhen(iso) {
    if (!iso) return '—';
    try {
        // #277: date + hour so multiple updates on the same day stay unambiguous.
        return new Date(iso).toLocaleString(undefined, {
            year: 'numeric', month: 'short', day: 'numeric',
            hour: '2-digit', minute: '2-digit',
        });
    } catch {
        return String(iso);
    }
}

export function audienceLabel(grant) {
    if (grant.all) return '<span class="ui-tag is-info">All users</span>';
    const names = grant.recipients || [];
    if (!names.length) return '<span class="ui-muted">Nobody</span>';
    return names.map((name) => `<span class="ui-chip">${escapeHtml(name)}</span>`).join(' ');
}

export async function fetchIncoming(kind = '') {
    const query = kind ? `?kind=${encodeURIComponent(kind)}` : '';
    const data = await apiRequest(`/api/sharing/incoming${query}`);
    return data?.grants || [];
}

export async function fetchOutgoing(kind = '') {
    const query = kind ? `?kind=${encodeURIComponent(kind)}` : '';
    const data = await apiRequest(`/api/sharing/outgoing${query}`);
    return data?.grants || [];
}

/** Live effective-permissions report for one outgoing grant (owner only). */
export async function fetchEffective(grantId) {
    const data = await apiRequest(`/api/sharing/grants/${encodeURIComponent(grantId)}/effective`);
    return data || {};
}

const ACCESS_META = {
    owner: { tag: 'is-info', label: 'Owner' },
    read: { tag: 'is-ok', label: 'View only' },
    none: { tag: 'is-bad', label: 'No access' },
};

/** Effective per-user permission table for the share ACL editor modal. */
export function effectiveTableHtml(report) {
    const rows = report?.rows || [];
    if (!rows.length) {
        return emptyState({
            icon: 'folder',
            title: 'No access rows',
            hint: 'This share does not address any account yet.',
        });
    }
    const body = rows.map((row) => {
        const meta = ACCESS_META[row.access] || ACCESS_META.none;
        const role = row.role === 'admin' ? ' <span class="ui-tag">admin</span>' : '';
        return `<tr>
            <td><div class="ui-list-row-main">${escapeHtml(row.username)}${role}</div></td>
            <td><span class="ui-tag ${meta.tag}">${meta.label}</span></td>
            <td class="ui-muted">${escapeHtml(row.detail || '')}</td>
        </tr>`;
    }).join('');
    const warning = report?.resource_ok === false
        ? '<div class="ui-callout" data-testid="sharing-effective-broken">The resource is unavailable — the owner or the path changed, so nobody but the owner can reach it right now.</div>'
        : '';
    return `${warning}<div class="ui-table-wrap"><table class="ui-table" data-testid="sharing-effective-table">
        <thead><tr><th>Account</th><th>Access</th><th>Detail</th></tr></thead>
        <tbody>${body}</tbody></table></div>
        <p class="ui-muted">Recipients can view and stream shared items — never edit or re-share them.</p>`;
}

export function incomingTableHtml(grants) {
    if (!grants.length) {
        return emptyState({
            icon: 'folder',
            title: 'Nothing shared with you',
            hint: 'Items another account shares with you appear here.',
        });
    }
    const rows = grants.map((grant) => {
        const meta = kindMeta(grant.kind);
        return `<tr data-share-grant="${escapeAttr(grant.id)}">
            <td>
                <div class="ui-list-row-main">${escapeHtml(grant.label || grant.resource)}</div>
                <div class="ui-muted">${escapeHtml(meta.label)}</div>
            </td>
            <td>${escapeHtml(grant.owner)}</td>
            <td>${escapeHtml(meta.app)}</td>
            <td>${escapeHtml(formatWhen(grant.updated_at || grant.created_at))}</td>
            <td class="actions">
                <button class="ui-btn small" data-share-open="${escapeAttr(grant.id)}"
                        data-testid="sharing-open-${escapeAttr(grant.id)}">Open</button>
            </td>
        </tr>`;
    }).join('');
    return `<div class="ui-table-wrap"><table class="ui-table" data-testid="sharing-incoming-table">
        <thead><tr><th>Shared item</th><th>Owner</th><th>App</th><th>Shared</th><th class="actions">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>`;
}

export function outgoingTableHtml(grants) {
    if (!grants.length) {
        return emptyState({
            icon: 'folder',
            title: 'You have not shared anything',
            hint: 'Use “Share with users…” in Files or the Sharing panel inside an app.',
        });
    }
    const rows = grants.map((grant) => {
        const meta = kindMeta(grant.kind);
        return `<tr data-share-grant="${escapeAttr(grant.id)}">
            <td>
                <div class="ui-list-row-main">${escapeHtml(grant.label || grant.resource)}</div>
                <div class="ui-muted">${escapeHtml(meta.label)}</div>
            </td>
            <td>${audienceLabel(grant)}</td>
            <td>${escapeHtml(formatWhen(grant.updated_at || grant.created_at))}</td>
            <td class="actions">
                <button class="ui-btn small" data-share-access="${escapeAttr(grant.id)}"
                        data-testid="sharing-access-${escapeAttr(grant.id)}">Access</button>
                <button class="ui-btn small" data-share-edit="${escapeAttr(grant.id)}"
                        data-testid="sharing-edit-${escapeAttr(grant.id)}">Edit</button>
                <button class="ui-btn small danger" data-share-revoke="${escapeAttr(grant.id)}"
                        data-testid="sharing-revoke-${escapeAttr(grant.id)}">Revoke</button>
            </td>
        </tr>`;
    }).join('');
    return `<div class="ui-table-wrap"><table class="ui-table" data-testid="sharing-outgoing-table">
        <thead><tr><th>Shared item</th><th>Shared with</th><th>Updated</th><th class="actions">Actions</th></tr></thead>
        <tbody>${rows}</tbody></table></div>`;
}

export function wireSharingActions(root, { grants = [], onOpen, onEdit, onRevoke, onAccess } = {}) {
    if (!root) return;
    const byId = new Map(grants.map((grant) => [grant.id, grant]));
    root.addEventListener('click', (event) => {
        const open = event.target.closest('[data-share-open]');
        if (open && onOpen) return onOpen(byId.get(open.dataset.shareOpen) || null);
        const access = event.target.closest('[data-share-access]');
        if (access && onAccess) return onAccess(byId.get(access.dataset.shareAccess) || null);
        const edit = event.target.closest('[data-share-edit]');
        if (edit && onEdit) return onEdit(byId.get(edit.dataset.shareEdit) || null);
        const revoke = event.target.closest('[data-share-revoke]');
        if (revoke && onRevoke) return onRevoke(byId.get(revoke.dataset.shareRevoke) || null);
    });
}

/** Open the owning app for a grant. Paths ask Files to navigate once mounted. */
export function openGrantApp(grant) {
    if (!grant) return;
    if (grant.kind === 'path') {
        openPathInFiles(grant.resource);
        return;
    }
    window.openApp?.(kindMeta(grant.kind).appId);
}
