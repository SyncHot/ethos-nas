// EthOS NAS — File Manager preview panel, properties dialog & shortcuts sheet
// (extracted from apps/files.js, #241). Owns _showProperties, the preview
// overlay (_previewState / fmShowPreview / fmClosePreview / fmToggleQuickLook)
// and the "?" / F1 cheat sheet. The import cycle with ../files.js is safe:
// every binding imported from files.js is only read inside function bodies,
// never at module-evaluation time (same pattern as files/trash.js,
// files/search.js, files/contextmenu.js and files/video.js).
import { escapeAttr, escapeHtml, formatBytes, getFileIcon } from '../../core/utils.js';
import { apiFetch, readErrorDetail } from '../../core/api.js';
import { addNotification } from '../../core/notification-center.js';
import { uiIcon, ICON_SIZES } from '../../core/icons.js';
import { _closeContextMenu } from './contextmenu.js';
import { _videoPlayer, fmOpenVideoPlayer, fmCloseVideoPlayer } from './video.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, _fmIsTextFile, _fmResolveSelectedPath,
    _IMAGE_EXTS, _AUDIO_EXTS, _VIDEO_EXTS, openEditorForPath, _downloadFile, _fmOverlayHost,
} from '../files.js';

export async function _showProperties(path, isDir) {
    // Close context menu first
    _closeContextMenu();
    
    const root = _getActiveFmRoot();
    if (!root) return;
    // #350: card shell has no .app-window — host the dialog on the FM container.
    const winEl = _fmOverlayHost(root);
    if (!winEl) return;

    let fileData = null;
    try {
        // Authoritative single-item metadata. Fetching the parent listing (the old
        // behaviour) failed for items outside the current directory (search view)
        // and reported the listing's item count in the Size row for folders.
        const resp = await apiFetch(`/api/files/stat?path=${encodeURIComponent(path)}`);
        if (resp.ok) fileData = await resp.json();
    } catch (e) { console.debug('[EthOS] Properties lookup failed:', e.message); }

    let size = '—';
    let modified = '—';
    let permissions = '';
    let owner = '';
    const type = isDir ? 'Directory' : 'File';
    
    if (fileData) {
        if (fileData.is_dir) {
            if (fileData.item_count != null) size = `${fileData.item_count} item${fileData.item_count === 1 ? '' : 's'}`;
        } else {
            size = formatBytes(fileData.size || 0);
        }
        modified = fileData.modified ? new Date(fileData.modified * 1000).toLocaleString() : '—';
        permissions = fileData.permissions || '';
        if (fileData.owner) owner = fileData.group ? `${fileData.owner}:${fileData.group}` : fileData.owner;
    }

    const name = path.split('/').filter(Boolean).pop() || path;
    const dialog = document.createElement('div');
    dialog.className = 'fm-props-dialog';
    dialog.setAttribute('data-testid', 'fm-props-dialog');

    let rowsHtml = `<span class="fm-props-label">Path</span><span class="fm-props-value mono">${escapeHtml(path)}</span>`;
    if (size !== '\u2014') rowsHtml += `<span class="fm-props-label">Size</span><span class="fm-props-value" data-testid="fm-props-size">${escapeHtml(size)}</span>`;
    // On-demand folder size (#45): /api/files/stat only returns item_count for
    // directories — the recursive byte walk is capped server-side, so it runs
    // when the user asks for it instead of on every Properties open.
    if (isDir && fileData) rowsHtml += `<span class="fm-props-label"></span><span class="fm-props-value"><button class="fm-act-btn" data-testid="fm-props-calc-size" style="font-size:11px;padding:3px 8px;">${uiIcon('ruler', ICON_SIZES.md)} Calculate folder size</button></span>`;
    if (modified !== '\u2014') rowsHtml += `<span class="fm-props-label">Modified</span><span class="fm-props-value">${escapeHtml(modified)}</span>`;
    if (owner) rowsHtml += `<span class="fm-props-label">Owner</span><span class="fm-props-value mono">${escapeHtml(owner)}</span>`;
    if (permissions) rowsHtml += `<span class="fm-props-label">Permissions</span><span class="fm-props-value mono">${escapeHtml(permissions)}</span>`;
    if (fileData && fileData.can_write === false) rowsHtml += `<span class="fm-props-label">Access</span><span class="fm-props-value" style="color:var(--ui-warn);">read-only</span>`;

    dialog.innerHTML = `
        <div class="fm-props-header">
            <div class="fm-props-icon">${getFileIcon(name, isDir ? 'dir' : 'file')}</div>
            <div style="flex:1;min-width:0;">
                <div class="fm-props-name">${escapeHtml(name)}</div>
                <div class="fm-props-type">${type}</div>
            </div>
            <button class="fm-props-close" data-testid="fm-props-close">&times;</button>
        </div>
        <div class="fm-props-body">${rowsHtml}</div>`;

    winEl.appendChild(dialog);

    // Close handlers
    dialog.querySelector('.fm-props-close').onclick = () => dialog.remove();
    const calcBtn = dialog.querySelector('[data-testid="fm-props-calc-size"]');
    if (calcBtn) {
        calcBtn.onclick = async () => {
            calcBtn.disabled = true;
            calcBtn.textContent = 'Calculating…';
            try {
                const resp = await apiFetch(`/api/files/stat?path=${encodeURIComponent(path)}&dir_size=1`);
                if (!resp.ok) throw new Error(await readErrorDetail(resp, 'Size calculation failed'));
                const d = await resp.json();
                const sizeEl = dialog.querySelector('[data-testid="fm-props-size"]');
                if (sizeEl) {
                    const items = d.item_count != null ? ` · ${d.item_count} item${d.item_count === 1 ? '' : 's'}` : '';
                    sizeEl.textContent = `${formatBytes(d.dir_size_bytes || 0)}${items}${d.dir_size_partial ? ' (partial — tree too large)' : ''}`;
                }
                calcBtn.remove();
            } catch (e) {
                addNotification(e.message, 'error');
                calcBtn.disabled = false;
                calcBtn.innerHTML = `${uiIcon('ruler', ICON_SIZES.md)} Calculate folder size`;
            }
        };
    }
    const closeOutside = (ev) => {
        if (!dialog.contains(ev.target)) { dialog.remove(); document.removeEventListener('mousedown', closeOutside); }
    };
    setTimeout(() => document.addEventListener('mousedown', closeOutside), 0);
}

// ── Preview Panel (image, audio, PDF & text/code) ────────────────────────────

const _previewState = { open: false, currentPath: null };

function _isPreviewableFile(fileType, name) {
    if (!fileType && !name) return false;
    const ext = name ? '.' + name.toLowerCase().split('.').pop() : '';
    if (_IMAGE_EXTS.has(ext) || _AUDIO_EXTS.has(ext) || ext === '.pdf') return true;
    if (_fmIsTextFile(name) || fileType === 'code' || fileType === 'text') return true;
    return false;
}

export function fmShowPreview(path, isDir) {
    if (_previewState.open && _previewState.currentPath === path) { fmClosePreview(); return; }
    // Target the specific FM window via the active root's overlay host
    // (#350: card shell hosts on the FM container — no .app-window there).
    const root = _getActiveFmRoot();
    const winEl = _fmOverlayHost(root);
    if (!winEl) return;
    
    // Remove any existing preview
    const existing = winEl.querySelector('.fm-preview-overlay');
    if (existing) existing.remove();

    const fileName = path.split('/').filter(Boolean).pop() || path;
    const ext = isDir ? '' : ('.' + fileName.toLowerCase().split('.').pop());
    const canEdit = !isDir && _fmIsTextFile(fileName);
    const token = localStorage.getItem('token') || '';

    const overlay = document.createElement('div');
    overlay.className = 'fm-preview-overlay active';
    overlay.setAttribute('data-testid', 'fm-preview-panel');
    overlay.innerHTML = `
        <div class="fm-preview-backdrop"></div>
        <div class="fm-preview-panel">
            <div class="fm-preview-header">
                <span class="fm-preview-title" data-testid="fm-preview-name">${isDir ? 'Folder' : escapeHtml(fileName)}</span>
                <div class="fm-preview-actions">
                    ${canEdit ? `<button class="fm-preview-action" data-testid="fm-preview-edit" title="Open in Code Editor">${uiIcon('edit', ICON_SIZES.lg)}</button>` : ''}
                    <button class="fm-preview-action" data-testid="fm-preview-download" title="Download">${uiIcon('download', ICON_SIZES.lg)}</button>
                    <button class="fm-preview-close" data-testid="fm-preview-close" title="Close">&times;</button>
                </div>
            </div>
            <div class="fm-preview-body"><div style="color: var(--text-3);">Loading…</div></div>
        </div>`;

    winEl.appendChild(overlay);
    
    // Trigger slide-in animation
    requestAnimationFrame(() => {
        overlay.querySelector('.fm-preview-panel').classList.add('open');
    });

    const body = overlay.querySelector('.fm-preview-body');
    const closeBtn = overlay.querySelector('.fm-preview-close');
    const backdrop = overlay.querySelector('.fm-preview-backdrop');
    
    // Close handlers
    const cleanup = () => { fmClosePreview(); };
    closeBtn.onclick = cleanup;
    backdrop.onclick = cleanup;
    const editBtn = overlay.querySelector('[data-testid="fm-preview-edit"]');
    if (editBtn) editBtn.onclick = () => { fmClosePreview(); openEditorForPath(path); };
    const dlBtn = overlay.querySelector('[data-testid="fm-preview-download"]');
    if (dlBtn) dlBtn.onclick = () => { _downloadFile(path, token); };

    // Escape key closes preview
    function onEsc(e) { if (e.key === 'Escape') { e.preventDefault(); fmClosePreview(); document.removeEventListener('keydown', onEsc); } }
    setTimeout(() => document.addEventListener('keydown', onEsc), 0);

    _previewState.open = true;
    _previewState.currentPath = path;
    
    // Load content based on file type
    if (!ext) { body.innerHTML = '<div style="color: var(--text-3);">Empty folder</div>'; return; }

    const rawUrl = `/api/files/raw?path=${encodeURIComponent(path)}&token=${encodeURIComponent(token)}`;
    if (_IMAGE_EXTS.has(ext)) {
        // Image preview — use raw endpoint for direct image rendering
        body.innerHTML = `<img src="${rawUrl}" alt="${escapeAttr(fileName)}" loading="lazy">`;
    } else if (_AUDIO_EXTS.has(ext)) {
        // Audio preview — the browser plays it inline, no download detour needed
        body.innerHTML = `<div class="fm-preview-audio"><div class="fm-preview-audio-art">${uiIcon('music', 40)}</div>` +
            `<audio controls autoplay src="${rawUrl}" data-testid="fm-preview-audio"></audio>` +
            `<div class="fm-preview-audio-name">${escapeHtml(fileName)}</div></div>`;
    } else if (ext === '.pdf') {
        body.innerHTML = `<iframe class="fm-preview-pdf" data-testid="fm-preview-pdf" src="${rawUrl}" title="${escapeAttr(fileName)}"></iframe>`;
    } else {
        // Text/code preview — fetch raw content and render
        apiFetch(`/api/files/raw?path=${encodeURIComponent(path)}`)
            .then(r => r.text())
            .then(text => {
                body.innerHTML = `<pre class="fm-preview-text">${escapeHtml(text.substring(0, 50000))}</pre>`;
            })
            .catch(() => { body.innerHTML = '<div style="color: var(--text-3);">Could not load file content</div>'; });
    }
}

function fmClosePreview() {
    // Target the specific FM window via the active root's overlay host
    // (#350: must match fmShowPreview's host or the overlay would leak).
    const root = _getActiveFmRoot();
    const winEl = _fmOverlayHost(root);
    if (!winEl) return;
    const overlay = winEl.querySelector('.fm-preview-overlay');
    if (overlay) {
        overlay.classList.remove('active');
        const panel = overlay.querySelector('.fm-preview-panel');
        if (panel) panel.classList.remove('open');
        setTimeout(() => { overlay.remove(); }, 250);
    }
    _previewState.open = false;
    _previewState.currentPath = null;
}

/**
 * Space — Quick Look. Previews the single selected file in place (text, image,
 * audio, PDF) or opens the video player, without leaving the listing.
 */
export function fmToggleQuickLook() {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (_previewState.open) { fmClosePreview(); return; }
    if (_videoPlayer.open) { fmCloseVideoPlayer(); return; }
    if (state._inTrash || state._searchTerm) return;
    if (state.selected.size !== 1) { addNotification('Select one file, then press Space to preview', 'info'); return; }
    const name = [...state.selected][0];
    const meta = state._fileMeta && state._fileMeta.get(name);
    if (meta && meta.is_dir) { addNotification('Press Enter to open the folder', 'info'); return; }
    const path = (meta && meta.path) || _fmResolveSelectedPath(state, root, name);
    const ext = '.' + (path.split('/').filter(Boolean).pop() || '').toLowerCase().split('.').pop();
    if (_VIDEO_EXTS.has(ext)) { fmOpenVideoPlayer(path); return; }
    if (_isPreviewableFile(meta && meta.file_type, name)) { fmShowPreview(path, false); return; }
    addNotification('No preview available for this file type', 'info');
}

// ── Shortcut cheat sheet ( "?" / F1 ) ───────────────────────────────────────

const _FM_SHORTCUT_GROUPS = [
    ['Navigation', [
        ['Ctrl+L', 'Edit path'], ['Alt+← / Alt+→', 'Back / Forward'],
        ['Backspace', 'Go to parent folder'], ['F5', 'Refresh'],
        ['↑ ↓ ← →', 'Move selection'], ['Home / End', 'First / last item'],
        ['Type-ahead', 'Jump to a name'],
    ]],
    ['Files', [
        ['Enter', 'Open'], ['Space', 'Quick Look'], ['F2', 'Rename'],
        ['Ctrl+C / Ctrl+X / Ctrl+V', 'Copy / Cut / Paste'],
        ['Ctrl+A', 'Select all'], ['Delete', 'Move to Trash'],
        ['Shift+Delete', 'Delete permanently'], ['Ctrl+Shift+N', 'New folder'],
        ['Ctrl+N', 'New empty file'], ['Ctrl+D', 'Star / unstar folder'],
    ]],
    ['Other', [
        ['/', 'Search'], ['Esc', 'Clear selection / close'], ['?', 'This cheat sheet'],
    ]],
];

export function fmShowShortcuts() {
    const existing = document.querySelector('.fm-shortcuts-overlay');
    if (existing) { existing.remove(); return; }
    const groups = _FM_SHORTCUT_GROUPS.map(([title, rows]) => `
        <div class="fm-shortcuts-group">
            <div class="fm-shortcuts-group-title">${escapeHtml(title)}</div>
            ${rows.map(([k, d]) => `<div class="fm-shortcuts-row"><kbd>${escapeHtml(k)}</kbd><span>${escapeHtml(d)}</span></div>`).join('')}
        </div>`).join('');
    const el = document.createElement('div');
    el.className = 'fm-shortcuts-overlay';
    el.setAttribute('data-testid', 'fm-shortcuts');
    el.innerHTML = `<div class="fm-shortcuts-dialog" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">
        <div class="fm-shortcuts-head"><span>${uiIcon('keyboard', ICON_SIZES.lg)} Keyboard shortcuts</span><button class="fm-props-close" data-testid="fm-shortcuts-close" aria-label="Close">${uiIcon('close', ICON_SIZES.lg)}</button></div>
        <div class="fm-shortcuts-body">${groups}</div>
    </div>`;
    document.body.appendChild(el);
    const close = () => { el.remove(); document.removeEventListener('keydown', onKey, true); };
    const onKey = (ev) => { if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); close(); } };
    document.addEventListener('keydown', onKey, true);
    el.addEventListener('mousedown', (ev) => { if (ev.target === el) close(); });
    el.querySelector('[data-testid="fm-shortcuts-close"]').onclick = close;
    el.querySelector('[data-testid="fm-shortcuts-close"]').focus();
}
