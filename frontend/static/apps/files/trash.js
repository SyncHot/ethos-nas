// EthOS NAS — File Manager Trash view (extracted from apps/files.js, #238).
// Per-user recycle bin; admins may switch to an all-users scope. The FM
// helpers below are imported from files.js — the import cycle is safe because
// they are only read inside function bodies, never at module-evaluation time
// (same pattern as fm-controls.js).
import { escapeAttr, escapeHtml } from '../../core/utils.js';
import { apiFetch, readErrorDetail } from '../../core/api.js';
import { addNotification } from '../../core/notification-center.js';
import { showConfirm as showModalConfirm } from '../../core/modal.js';
import { uiIcon, ICON_SIZES } from '../../core/icons.js';
import {
    _fmIsAdmin, _getActiveFmRoot, _getFmStateForRoot, _fmSyncActionButtons,
    _trackFileOp, _fmReportOpResult, svgIcon,
} from '../files.js';

export async function fmOpenTrash(scope) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    const contentEl = root.querySelector('.fm-content');
    const breadcrumbEl = root.querySelector('.fm-breadcrumb');
    if (!contentEl) return;
    // Scope is sticky per window so restore/delete refreshes keep the view the
    // admin selected; non-admins are always pinned to their own trash.
    const isAdmin = _fmIsAdmin();
    const wanted = (scope === 'all' || scope === 'mine') ? scope : (state._trashScope || 'mine');
    state._trashScope = (isAdmin && wanted === 'all') ? 'all' : 'mine';
    const showAll = state._trashScope === 'all';
    contentEl.classList.remove('fm-grid');  // trash renders a table / centered states, not grid items
    state._inTrash = true;
    // The trash is a different namespace. Keeping the folder selection meant
    // Delete here resolved an old name against the old folder and trashed a
    // file the user never selected.
    state.selected.clear();
    state._anchorName = null;
    state._searchTerm = '';
    state._trashSelected = new Set();
    _fmSyncActionButtons(root, state);
    const seq = (state._loadSeq = (state._loadSeq || 0) + 1);
    if (breadcrumbEl) breadcrumbEl.innerHTML = showAll
        ? `<span class="fm-crumb" style="color:var(--accent);">${uiIcon('trash', ICON_SIZES.md)} Trash — all users</span>`
        : `<span class="fm-crumb" style="color:var(--accent);">${uiIcon('trash', ICON_SIZES.md)} Trash</span>`;
    contentEl.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;"><div class="ui-spinner"></div></div>';
    try {
        const resp = await apiFetch(showAll ? '/api/files/trash?all=1' : '/api/files/trash');
        if (!resp.ok) throw new Error(await readErrorDetail(resp, 'Could not load Trash'));
        const data = await resp.json();
        if (state._loadSeq !== seq) return;   // user navigated away meanwhile
        const items = data.items || [];
        const itemsEl = root.querySelector('[data-testid="fm-statusbar-items"]');
        if (itemsEl) itemsEl.textContent = `${items.length} item${items.length === 1 ? '' : 's'} in trash`;
        const scopeToggle = isAdmin
            ? `<button class="fm-act-btn" data-action="fm-trash-scope" data-testid="fm-trash-scope-toggle">${showAll ? uiIcon('user', ICON_SIZES.md) + ' Show only mine' : uiIcon('users', ICON_SIZES.md) + ' Show all users'}</button>`
            : '';
        if (items.length === 0) {
            // Keep the admin scope toggle reachable even when this view is empty
            // (otherwise an empty personal bin could hide other users' items).
            contentEl.innerHTML = `<div class="fm-trash-toolbar">${scopeToggle}<span class="fm-trash-info">Trash is empty</span></div><div style="display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;color: var(--text-3);font-size:14px;min-height:160px;"><div style="font-size:40px;margin-bottom:12px;">${uiIcon('trash', 40)}</div>Trash is empty</div>`;
            return;
        }
        let html = `<div class="fm-trash-toolbar">
            <button class="fm-act-btn fm-act-danger" data-action="fm-trash-empty" data-all="${showAll}" data-testid="fm-trash-empty">${uiIcon('trash', ICON_SIZES.md)} ${showAll ? 'Empty All Trash' : 'Empty Trash'}</button>
            <button class="fm-act-btn" data-testid="fm-trash-delete-selected" disabled>${uiIcon('trash', ICON_SIZES.md)} Delete selected</button>
            ${scopeToggle}
            <span class="fm-trash-info">${items.length} item${items.length === 1 ? '' : 's'} ${showAll ? 'across all users' : 'in your trash'}</span>
        </div>
        <table class="fm-list-table"><thead><tr>
            <th style="width:34px;"><input type="checkbox" data-testid="fm-trash-select-all" aria-label="Select all trash items"></th>
            <th style="cursor:default;">Name</th>
            ${showAll ? '<th style="cursor:default;width:140px;">Owner</th>' : ''}
            <th style="cursor:default;width:auto;">Original Path</th>
            <th style="text-align:right !important;cursor:default;width:210px;">Actions</th>
        </tr></thead><tbody>`;
        for (const item of items) {
            const safeName = escapeAttr(item.name);
            const owner = String(item.owner || '');
            // #212: the owner argument is only passed in the all-users scope
            // (data-owner stays empty otherwise → handler passes undefined).
            const ownerAttr = showAll ? escapeAttr(owner) : '';
            const ownerCell = showAll
                ? `<td style="color:var(--fm-secondary);font-size:12px;">${escapeHtml(owner || '—')}</td>`
                : '';
            html += `<tr class="fm-trash-row" data-name="${safeName}"${showAll ? ` data-owner="${escapeAttr(owner)}"` : ''}>
                <td style="width:34px;"><input type="checkbox" data-trash-select="${safeName}" data-owner="${escapeAttr(owner)}" aria-label="Select ${safeName}"></td>
                <td><span>${item.is_dir ? svgIcon('<path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>', 16) : svgIcon('<path d="M13 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V9z"/><polyline points="13,2 13,9 20,9"/>', 16)}<span class="fm-file-name-inline">${escapeHtml(item.name)}</span></span></td>
                ${ownerCell}
                <td style="color:var(--fm-secondary);font-size:12px;">${escapeHtml(item.original_path || '—')}</td>
                <td style="text-align:right;white-space:nowrap;">
                    <button class="btn-ghost" data-testid="fm-trash-restore-${escapeAttr(item.name)}" data-action="fm-trash-restore" data-name="${safeName}" data-owner="${ownerAttr}" style="font-size:11px;padding:3px 8px;color:var(--ui-ok);">${uiIcon('undo', ICON_SIZES.md)} Restore</button>
                    <button class="btn-ghost" data-testid="fm-trash-delete-${escapeAttr(item.name)}" data-action="fm-trash-delete" data-name="${safeName}" data-owner="${ownerAttr}" style="font-size:11px;padding:3px 8px;color:var(--ui-bad);">${uiIcon('trash', ICON_SIZES.md)} Delete</button>
                </td>
            </tr>`;
        }
        html += '</tbody></table>';
        contentEl.innerHTML = html;
        _fmWireTrashSelection(contentEl);
        root.querySelectorAll('.fm-sidebar-item').forEach(el => el.classList.remove('active'));
    } catch (e) {
        contentEl.innerHTML = `<div style="display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;color:var(--ui-bad);min-height:150px;"><div style="margin-bottom:8px;">${uiIcon('error', 32)}</div><p>${escapeHtml(e.message)}</p></div>`;
    }
}

/** Admin-only: switch the Trash view between "my items" and "all users". */
export function fmTrashToggleScope() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    fmOpenTrash(state._trashScope === 'all' ? 'mine' : 'all');
}

/** Wire the Trash table checkboxes (no inline handlers → no new globals). */
function _fmWireTrashSelection(contentEl) {
    const all = contentEl.querySelector('[data-testid="fm-trash-select-all"]');
    const boxes = [...contentEl.querySelectorAll('[data-trash-select]')];
    const button = contentEl.querySelector('[data-testid="fm-trash-delete-selected"]');
    const refresh = () => {
        const checked = boxes.filter(cb => cb.checked).length;
        if (button) {
            button.disabled = checked === 0;
            button.innerHTML = `${uiIcon('trash', ICON_SIZES.md)} Delete selected${checked ? ` (${checked})` : ''}`;
        }
        if (all) {
            all.checked = checked > 0 && checked === boxes.length;
            all.indeterminate = checked > 0 && checked < boxes.length;
        }
    };
    boxes.forEach(cb => cb.addEventListener('change', refresh));
    if (all) all.addEventListener('change', () => {
        boxes.forEach(cb => { cb.checked = all.checked; });
        refresh();
    });
    if (button) button.addEventListener('click', () => { fmTrashDeleteSelected(); });
    refresh();
}

/** Permanently delete checked Trash rows (one op, one progress card). */
async function fmTrashDeleteSelected() {
    const root = _getActiveFmRoot(); if (!root) return;
    const boxes = [...root.querySelectorAll('[data-trash-select]:checked')];
    if (!boxes.length) return addNotification('No trash items selected', 'info');
    const items = boxes.map(cb => ({
        name: cb.getAttribute('data-trash-select'),
        owner: cb.getAttribute('data-owner') || null,
    }));
    const label = items.length === 1 ? `"${items[0].name}"` : `${items.length} items`;
    if (!await showModalConfirm('Permanently Delete',
        `Permanently delete ${label} from Trash? This cannot be undone.`)) return;
    await _fmPurgeTrashItems(items, 'Delete from Trash');
}

/** Shared op-tracked permanent delete for Trash entries. */
async function _fmPurgeTrashItems(items, title) {
    const root = _getActiveFmRoot();
    const state = root ? _getFmStateForRoot(root) : null;
    if (state && state._deleteBusy) {
        addNotification('A delete operation is already running', 'warning');
        return null;
    }
    if (state) state._deleteBusy = true;
    try {
        const resp = await apiFetch('/api/files/trash/items', {
            method: 'DELETE', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items }),
        });
        if (!resp.ok) {
            addNotification(await readErrorDetail(resp, `HTTP ${resp.status}`), 'error');
            return null;
        }
        const { op_id: opId } = await resp.json();
        const result = await _trackFileOp(opId, items.length, 'purge', { deferMs: 400 });
        if (!result) return null;
        _fmReportOpResult(result, title, 'deleted from Trash');
        document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
        fmOpenTrash();
        return result;
    } catch (e) {
        addNotification(e.message, 'error');
        return null;
    } finally {
        if (state) state._deleteBusy = false;
    }
}

export async function fmTrashRestore(name, owner) {
    const where = owner ? ` from ${owner}'s trash` : '';
    if (!await showModalConfirm('Restore', `Restore "${name}"${where} to its original location?`)) return;
    const url = owner
        ? `/api/files/trash/restore?owner=${encodeURIComponent(owner)}`
        : '/api/files/trash/restore';
    try {
        const resp = await apiFetch(url, {
            method: 'POST', headers: {'Content-Type':'application/json'},
            body: JSON.stringify({ name })
        });
        if (!resp.ok) { addNotification(await readErrorDetail(resp, 'Restore failed'), 'error'); return; }
        const d = await resp.json().catch(() => ({}));
        addNotification(d.fallback_home ? `"${name}" restored to ${d.restored_to} (original location missing)` : `"${name}" restored`, 'success');
        document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
        fmOpenTrash();
    } catch(e) { addNotification(e.message, 'error'); }
}

export async function fmTrashPermanentDelete(name, owner) {
    if (!await showModalConfirm('Permanently Delete', `Permanently delete "${name}"? This cannot be undone.`)) return;
    await _fmPurgeTrashItems([{ name, owner: owner || null }], 'Permanently Delete');
}

export async function fmEmptyTrash(allUsers = false) {
    const title = allUsers ? 'Empty All Trash' : 'Empty Trash';
    const msg = allUsers
        ? "Permanently delete ALL items in every user's trash? This cannot be undone."
        : 'Permanently delete ALL items in your trash? This cannot be undone.';
    if (!await showModalConfirm(title, msg)) return;
    const root = _getActiveFmRoot();
    const state = root ? _getFmStateForRoot(root) : null;
    if (state && state._deleteBusy) return addNotification('A delete operation is already running', 'warning');
    if (state) state._deleteBusy = true;
    try {
        const resp = await apiFetch(allUsers ? '/api/files/trash/all?all=1' : '/api/files/trash/all', { method: 'DELETE' });
        if (!resp.ok) {
            addNotification(await readErrorDetail(resp, 'Empty trash failed'), 'error');
            return;
        }
        const { op_id: opId, total } = await resp.json();
        if (!opId) {
            addNotification('Trash is already empty', 'info');
            document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
            fmOpenTrash();
            return;
        }
        const result = await _trackFileOp(opId, total || 1, 'purge', { deferMs: 400 });
        if (!result) return;
        _fmReportOpResult(result, title, 'deleted from Trash');
        // Permanent deletion does not broadcast a directory mutation — refresh
        // the desktop Trash badge locally.
        document.dispatchEvent(new CustomEvent('ethos:trash-changed'));
        fmOpenTrash();
    } catch(e) { addNotification(e.message, 'error'); }
    finally { if (state) state._deleteBusy = false; }
}
