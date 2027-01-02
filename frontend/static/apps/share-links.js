// EthOS NAS — Shared Links (single-pane shell)
// Public tokenised share URLs for files and folders.
import { escapeAttr, escapeHtml } from '../core/utils.js';
import { apiRequest } from '../core/api.js';
import { skeletonRows, emptyState, errorState, wireStateActions } from '../core/states.js';
import { showConfirm } from '../core/modal.js';
import { notify } from '../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../core/icons.js';
import { logError } from '../core/logger.js';
import { consumeContext } from '../core/app-links.js';
import { mountShell } from '../core/ui-shell.js';

const STATUS_META = {
    active: { label: 'Active', tone: 'is-ok' },
    expired: { label: 'Expired', tone: '' },
    limit_reached: { label: 'Limit reached', tone: 'is-warn' },
};

let shell = null;
let links = [];
let busy = false;

function _linkUrl(token) {
    return `${location.origin}/api/share-links/public/${token}`;
}

function _fmtDate(iso) {
    if (!iso) return '—';
    try {
        return new Date(iso).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    } catch (err) {
        logError('Shared links: could not format a date', err?.message || String(err));
        return String(iso);
    }
}

export async function renderShareLinksPage(body) {
    if (!body) return;
    // Pre-fill path when opened from Files' "Share link…" context menu.
    const ctx = consumeContext('shared-links');
    const prefillPath = ctx && ctx.path ? escapeAttr(ctx.path) : '';
    const prefillName = ctx && ctx.name ? escapeAttr(ctx.name) : '';

    shell?.destroy();
    shell = mountShell(body, {
        idPrefix: 'share-links',
        title: 'Shared Links',
        subtitle: 'Public, tokenised URLs for files and folders.',
        icon: 'link',
        sections: [{ id: 'links', label: 'Links' }],
        rail: false,
        note: 'Anyone with the URL can download until it expires.',
    });

    shell.view.innerHTML = `
        <section class="ui-panel" data-testid="sl-create-panel">
            <div class="ui-toolbar">
                <h2>New share link</h2>
                <span class="ui-tag is-info">public URL</span>
            </div>
            <div class="ui-fields ui-panel-body">
                <div class="ui-field full">
                    <label for="slNewAlbum">Photos album (optional — live share, private items excluded)</label>
                    <select id="slNewAlbum" class="ui-select" data-testid="sl-new-album" aria-label="Photos album">
                        <option value="">— from a path below —</option>
                    </select>
                </div>
                <div class="ui-field full">
                    <label for="slNewPath">Path (file or folder)</label>
                    <input id="slNewPath" class="ui-input mono" data-testid="sl-new-path" placeholder="/home/user/photos/vacation.jpg" value="${prefillPath}">
                </div>
                <div class="ui-field">
                    <label for="slNewName">Label (optional)</label>
                    <input id="slNewName" class="ui-input" data-testid="sl-new-name" placeholder="vacation.jpg" value="${prefillName}">
                </div>
                <div class="ui-field">
                    <label for="slNewExpiry">Expires</label>
                    <select id="slNewExpiry" class="ui-select" data-testid="sl-new-expiry" aria-label="Expiry">
                        <option value="">Never</option>
                        <option value="1">1 day</option>
                        <option value="7">7 days</option>
                        <option value="30">30 days</option>
                    </select>
                </div>
                <div class="ui-field">
                    <label for="slNewMaxDl">Max downloads</label>
                    <input id="slNewMaxDl" class="ui-input" data-testid="sl-new-maxdl" type="number" min="1" placeholder="∞">
                </div>
                <div class="ui-field">
                    <label for="slNewPassword">Password (optional, min 8 chars)</label>
                    <input id="slNewPassword" class="ui-input" data-testid="sl-new-password" type="password" autocomplete="new-password" placeholder="none" minlength="8">
                </div>
            </div>
            <div class="ui-form-actions">
                <button id="slCreateBtn" class="ui-btn primary" data-testid="sl-create-btn">${uiIcon('plus', ICON_SIZES.sm)} Create link</button>
            </div>
        </section>

        <section class="ui-panel">
            <div class="ui-table-wrap">
                <table class="ui-table" data-testid="sl-table">
                    <thead><tr><th>Name</th><th>Path</th><th>Created</th><th>Expires</th><th>Downloads</th><th>Status</th><th class="actions">Actions</th></tr></thead>
                    <tbody id="slTableBody"><tr><td colspan="7">${skeletonRows(5)}</td></tr></tbody>
                </table>
            </div>
        </section>`;

    shell.view.querySelector('#slCreateBtn')?.addEventListener('click', () => createLink());
    shell.view.querySelector('#slTableBody')?.addEventListener('click', (event) => {
        const button = event.target.closest('[data-act]');
        if (button) handleRowAction(button);
    });
    shell.view.querySelector('#slNewPath')?.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') createLink();
    });

    loadAlbumOptions();
    await loadLinks();
}

// Fill the album picker from the gallery index; silently skipped when the
// Photos backend is unavailable so path sharing keeps working.
async function loadAlbumOptions() {
    if (!shell) return;
    const select = shell.view.querySelector('#slNewAlbum');
    if (!select) return;
    try {
        const data = await apiRequest('/api/gallery/albums');
        if (!shell.root.isConnected) return;
        const albums = (data.albums || []).filter((a) => a && a.id);
        for (const album of albums) {
            const option = document.createElement('option');
            option.value = String(album.id);
            option.textContent = `${album.name || 'Album'} (${Number(album.count) || 0} items)`;
            select.appendChild(option);
        }
    } catch (err) {
        logError('Shared links: album list unavailable', err?.detail || err?.message);
    }
}

async function loadLinks() {
    if (!shell) return;
    const tbody = shell.view.querySelector('#slTableBody');
    if (!tbody) return;
    try {
        const data = await apiRequest('/api/share-links');
        if (!shell.root.isConnected) return;
        links = data.links || [];

        if (!links.length) {
            tbody.innerHTML = `<tr><td colspan="7">${emptyState({ icon: 'folder', title: 'No share links yet', hint: 'Create one above to share a file or folder.' })}</td></tr>`;
            shell.setStatus('No links', 'warn');
            return;
        }

        tbody.innerHTML = links.map((link) => {
            const status = STATUS_META[link.status] || STATUS_META.active;
            const downloads = link.max_downloads ? `${link.downloads}/${link.max_downloads}` : String(link.downloads);
            const album = link.kind === 'album';
            const multi = !album && Array.isArray(link.files) && link.files.length > 0;
            const pathCell = album
                ? `<span class="ui-tag is-info">${uiIcon('camera', ICON_SIZES.sm)} Photos album · live</span>`
                : multi
                    ? `<span title="${escapeAttr(link.files.join('\n'))}">${link.files.length} photos</span>`
                    : escapeHtml(link.path);
            return `<tr data-testid="sl-row-${escapeAttr(link.id)}">
                <td>
                    <div>${escapeHtml(link.name)}${link.password_protected ? ` <span class="ui-tag is-warn" title="Password protected">${uiIcon('lock', ICON_SIZES.sm)} Protected</span>` : ''}</div>
                    <p class="ui-muted path sl-url-cell" title="${escapeAttr(_linkUrl(link.token))}">${escapeHtml(_linkUrl(link.token))}</p>
                </td>
                <td class="path">${pathCell}</td>
                <td>${escapeHtml(_fmtDate(link.created_at))}</td>
                <td>${escapeHtml(link.expires_at ? _fmtDate(link.expires_at) : 'Never')}</td>
                <td class="num">${escapeHtml(downloads)}</td>
                <td><span class="ui-tag ${status.tone}">${status.label}</span></td>
                <td class="actions"><div class="ui-row ui-row-actions-end">
                    <button class="ui-btn small" data-act="copy" data-token="${escapeAttr(link.token)}">Copy</button>
                    <button class="ui-btn small" data-act="open" data-token="${escapeAttr(link.token)}">Open</button>
                    <button class="ui-btn small danger" data-act="del" data-id="${escapeAttr(link.id)}">Delete</button>
                </div></td>
            </tr>`;
        }).join('');

        shell.setStatus(`${links.length} link(s)`, 'ok');
    } catch (err) {
        if (!shell.root.isConnected) return;
        tbody.innerHTML = `<tr><td colspan="7">${errorState({ detail: err?.detail || err?.message || 'Unknown error' })}</td></tr>`;
        // #279: the error card's Retry button must re-run loadLinks — without
        // this wiring the button rendered but did nothing (audit #66 F-retry).
        wireStateActions(tbody, { retry: loadLinks });
        shell.setStatus('Could not read share links', 'error');
        logError('Shared links: list unavailable', err?.detail || err?.message);
    }
}

async function createLink() {
    if (busy || !shell) return;
    const albumId = (shell.view.querySelector('#slNewAlbum')?.value || '').trim();
    const pathEl = shell.view.querySelector('#slNewPath');
    const path = (pathEl?.value || '').trim();
    if (!albumId && !path) {
        notify({ kind: 'warning', message: 'Pick a Photos album or enter a file/folder path' });
        return;
    }

    busy = true;
    const button = shell.view.querySelector('#slCreateBtn');
    button.disabled = true;
    button.textContent = 'Creating…';
    try {
        const payload = albumId ? { album_id: albumId } : { path };
        const name = (shell.view.querySelector('#slNewName')?.value || '').trim();
        if (name) payload.name = name;
        const expires = shell.view.querySelector('#slNewExpiry')?.value;
        if (expires) payload.expires_in_days = Number(expires);
        const maxDownloads = parseInt(shell.view.querySelector('#slNewMaxDl')?.value || '', 10);
        if (maxDownloads > 0) payload.max_downloads = maxDownloads;
        const password = shell.view.querySelector('#slNewPassword')?.value || '';
        if (password) payload.password = password;

        const link = await apiRequest('/api/share-links', { method: 'POST', body: payload });
        pathEl.value = '';
        shell.view.querySelector('#slNewName').value = '';
        const pwEl = shell.view.querySelector('#slNewPassword');
        if (pwEl) pwEl.value = '';
        notify({ kind: 'success', message: `Share link created for “${link.name}”` });
        await loadLinks();
    } catch (err) {
        logError('Shared links: create failed', err?.detail || err?.message);
        notify({ kind: 'error', message: err?.detail || err?.message || 'Could not create the link' });
    } finally {
        busy = false;
        if (button.isConnected) {
            button.disabled = false;
            button.innerHTML = `${uiIcon('plus', ICON_SIZES.sm)} Create link`;
        }
    }
}

async function handleRowAction(button) {
    const action = button.dataset.act;
    if (action === 'copy') {
        const copied = await copyText(_linkUrl(button.dataset.token));
        if (copied) flashCopied(button);
    } else if (action === 'open') {
        window.open(_linkUrl(button.dataset.token), '_blank', 'noopener');
    } else if (action === 'del') {
        const ok = await showConfirm('Delete share link', 'Anyone holding this URL will lose access. Continue?', { danger: true });
        if (!ok) return;
        try {
            await apiRequest(`/api/share-links/${encodeURIComponent(button.dataset.id)}`, { method: 'DELETE' });
            notify({ kind: 'success', message: 'Share link deleted' });
            await loadLinks();
        } catch (err) {
            logError('Shared links: delete failed', err?.detail || err?.message);
            notify({ kind: 'error', message: err?.detail || err?.message || 'Could not delete the link' });
        }
    }
}

function flashCopied(button) {
    const original = button.textContent;
    button.textContent = 'Copied';
    button.disabled = true;
    setTimeout(() => { button.textContent = original; button.disabled = false; }, 1400);
}

async function copyText(text) {
    try {
        await navigator.clipboard.writeText(text);
        notify({ kind: 'success', message: 'Link copied to clipboard' });
        return true;
    } catch (err) {
        logError('Shared links: clipboard unavailable', err?.message || String(err));
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.style.position = 'fixed';
        textarea.style.left = '-9999px';
        document.body.appendChild(textarea);
        textarea.select();
        try {
            document.execCommand('copy');
            notify({ kind: 'success', message: 'Link copied to clipboard' });
            return true;
        } catch (fallbackError) {
            logError('Shared links: fallback copy failed', fallbackError?.message || String(fallbackError));
            notify({ kind: 'error', message: 'Failed to copy link' });
            return false;
        } finally {
            textarea.remove();
        }
    }
}
