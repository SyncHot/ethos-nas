// EthOS NAS — File Manager context menu (extracted from apps/files.js, #236).
// Owns the menu engine (_fmBuildContextMenu/_closeContextMenu), the
// empty-space menu (fmShowBackgroundContextMenu) and the item menu
// (fmShowItemContextMenu). The import cycle with ../files.js is safe: every
// binding imported from files.js is only read inside function bodies, never at
// module-evaluation time (same pattern as files/trash.js and files/search.js).
import { escapeHtml } from '../../core/utils.js';
import { setContext } from '../../core/app-links.js';
import { openShareDialog } from '../../core/share-dialog.js';
import { fmOpenTrash, fmEmptyTrash } from './trash.js';
import { fmShowFileVersions } from './versions.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, svgIcon,
    _fmClipboard, _fmClipboardEmpty, _fmCloseSortMenu, _fmItemElFromEvent,
    _fmOpenGalleryOrPreview, _fmIsFavorite, openEditorForPath,
    _isArchivePath, _selectedArchivePaths, _extractArchives, _extractToDialog,
    _downloadFile, _copyPathToClipboard, _showProperties, _renameItem,
    _IMAGE_EXTS, _VIDEO_EXTS, fmRenderGridItems,
    fmNavigateTo, fmShowPreview, fmOpenInNewWindow, fmOpenVideoPlayer,
    fmCutSelected, fmCopySelected, fmPaste, fmUndoLastOp, fmSelectAll,
    fmRefresh, fmZipSelected, fmDeleteSelected, fmHardDeleteSelected,
    fmToggleFavorite, fmNewFolder, fmNewFile,
} from '../files.js';

// ── Context Menu ─────────────────────────────────────────────────────────────

// ── Context menu engine (item menu + empty-space menu) ───────────────────────
// A menu used to stay on screen until one of its entries was clicked; it now
// closes on outside click, Escape and window blur like a native menu.
let _fmMenuEl = null;
let _fmMenuCleanup = null;

export function _closeContextMenu() {
    if (_fmMenuEl) { try { _fmMenuEl.remove(); } catch { /* already detached */ } _fmMenuEl = null; }
    if (_fmMenuCleanup) { try { _fmMenuCleanup(); } catch { /* listeners already gone */ } _fmMenuCleanup = null; }
}

/**
 * Render a context menu at (x, y).
 *
 * @param {number} x viewport X
 * @param {number} y viewport Y
 * @param {Array<object|null>} items entries `{label, icon, action, testid?, key?, danger?, disabled?}`,
 *        `null` for a separator
 */
export function _fmBuildContextMenu(x, y, items) {
    _closeContextMenu();
    _fmCloseSortMenu();
    const menu = document.createElement('div');
    menu.className = 'fm-context-menu';
    menu.setAttribute('data-testid', 'fm-ctx-menu');
    for (const item of items) {
        if (item === null) {
            const s = document.createElement('div');
            s.className = 'fm-ctx-sep';
            menu.appendChild(s);
            continue;
        }
        const btn = document.createElement('button');
        btn.className = 'fm-ctx-item' + (item.danger ? ' fm-ctx-danger' : '');
        if (item.testid) btn.setAttribute('data-testid', item.testid);
        if (item.disabled) {
            btn.disabled = true;
            btn.style.opacity = '0.45';
            btn.style.cursor = 'default';
        } else {
            btn.onclick = (ev) => { ev.stopPropagation(); _closeContextMenu(); item.action(); };
        }
        btn.innerHTML = `<span class="fm-ctx-ic">${svgIcon(item.icon, 15)}</span><span>${escapeHtml(item.label)}</span>`
            + (item.key ? `<span class="fm-ctx-key">${escapeHtml(item.key)}</span>` : '');
        menu.appendChild(btn);
    }
    document.body.appendChild(menu);
    // Clamp to the viewport using the measured size (menus differ in height).
    const w = menu.offsetWidth || 220, h = menu.offsetHeight || 200;
    menu.style.left = Math.max(8, Math.min(x, window.innerWidth - w - 8)) + 'px';
    menu.style.top = Math.max(8, Math.min(y, window.innerHeight - h - 8)) + 'px';
    const onDown = (ev) => { if (!menu.contains(ev.target)) _closeContextMenu(); };
    const onKey = (ev) => { if (ev.key === 'Escape') { ev.stopPropagation(); _closeContextMenu(); } };
    const onBlur = () => _closeContextMenu();
    setTimeout(() => {
        document.addEventListener('mousedown', onDown, true);
        document.addEventListener('keydown', onKey, true);
        window.addEventListener('blur', onBlur);
    }, 0);
    _fmMenuEl = menu;
    _fmMenuCleanup = () => {
        document.removeEventListener('mousedown', onDown, true);
        document.removeEventListener('keydown', onKey, true);
        window.removeEventListener('blur', onBlur);
    };
}

/** Right-click on empty space: create / paste / select / refresh. */
export function fmShowBackgroundContextMenu(e, container) {
    e.preventDefault();
    e.stopPropagation();
    const root = container || (e.target && e.target.closest ? e.target.closest('[data-fm-win]') : null);
    const state = _getFmStateForRoot(root);
    if (!state) return;

    if (state._inTrash) {
        _fmBuildContextMenu(e.clientX, e.clientY, [
            { testid: 'fm-bg-trash-refresh', label: 'Refresh', key: 'F5', icon: '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>', action: () => fmOpenTrash() },
            null,
            { testid: 'fm-bg-trash-empty', label: 'Empty Trash…', danger: true, icon: '<polyline points="3,6 5,6 21,6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/>', action: () => fmEmptyTrash() },
        ]);
        return;
    }

    const writable = state._canWrite !== false;
    const clipCount = _fmClipboard.paths.length;
    _fmBuildContextMenu(e.clientX, e.clientY, [
        { testid: 'fm-bg-new-folder', label: 'New Folder…', key: 'Ctrl+Shift+N', disabled: !writable, icon: '<path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/><line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/>', action: () => fmNewFolder() },
        { testid: 'fm-bg-new-file', label: 'New Empty File…', key: 'Ctrl+N', disabled: !writable, icon: '<path d="M13 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V9z"/><polyline points="13,2 13,9 20,9"/>', action: () => fmNewFile() },
        null,
        { testid: 'fm-bg-paste', label: clipCount ? `Paste ${clipCount} item${clipCount > 1 ? 's' : ''}` : 'Paste', key: 'Ctrl+V', disabled: !writable || clipCount === 0, icon: '<path d="M16 4h2a2 2 0 012 2v14a2 2 0 01-2 2H6a2 2 0 01-2-2V6a2 2 0 012-2h2"/><rect x="8" y="2" width="8" height="4" rx="1"/>', action: () => fmPaste() },
        { testid: 'fm-bg-undo', label: 'Undo last move/rename', key: 'Ctrl+Z', icon: '<polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>', action: () => fmUndoLastOp() },
        null,
        { testid: 'fm-bg-select-all', label: 'Select All', key: 'Ctrl+A', icon: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M8 12l3 3 5-6"/>', action: () => fmSelectAll() },
        { testid: 'fm-bg-refresh', label: 'Refresh', key: 'F5', icon: '<polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>', action: () => fmRefresh() },
        { testid: 'fm-bg-upload', label: 'Upload Files…', disabled: !writable, icon: '<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="17,8 12,3 7,8"/><line x1="12" y1="3" x2="12" y2="15"/>', action: () => root.querySelector('input.fm-file-input')?.click() },
    ]);
}

export function fmShowItemContextMenuOrBackground(e, container) {
    // Item-level delegated handlers (#212) deal with rows; this is the empty-space case.
    const itemEl = _fmItemElFromEvent(e, container);
    if (itemEl || (e.target.closest && e.target.closest('[data-contextmenu-action="fm-item-context"]'))) return;
    fmShowBackgroundContextMenu(e, container);
}

export function fmShowItemContextMenu(e, path, name, isDir) {
    e.preventDefault();
    e.stopPropagation();
    _closeContextMenu(); // close any existing menu first

    const state = _getFmStateForRoot(_getActiveFmRoot());
    if (!state) return;

    // Standard file-manager behavior: keep the current multi-selection when the
    // right-clicked item is part of it (e.g. after a shift-select); otherwise select just this item.
    if (name !== '..' && !state.selected.has(name)) {
        state.selected = new Set([name]);
        state._anchorName = name;
        fmRenderGridItems();
    }
    const selCount = Math.max(1, state.selected.size);
    const selLabel = (singular, plural) => selCount > 1 ? plural : singular;

    const items = [];
    const sep = () => items.push(null);

    // Open / Navigate (directories only)
    if (isDir && name !== '..') {
        items.push({ testid: 'fm-ctx-open', label: 'Open', icon: '<path d="M18 13v6a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h6"/><polyline points="15,3 21,3 21,9"/><line x1="10" y1="14" x2="21" y2="3"/>', action: () => fmNavigateTo(path) });
        items.push({ testid: 'fm-ctx-open-gallery', label: 'Open in Gallery', icon: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21,15 16,10 5,21"/>', action: () => { window.__fmGalleryCtx = { folder: path }; _fmOpenGalleryOrPreview(path); } });
        items.push({ testid: 'fm-ctx-new-window', label: 'Open in New Window', icon: '<rect x="3" y="3" width="18" height="14" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/>', action: () => fmOpenInNewWindow(path) });
        sep();
    }

    // Cut / Copy / Paste — the clipboard is shared by all Files windows
    const hasClip = !_fmClipboardEmpty();
    if (hasClip) {
        items.push({ testid: 'fm-ctx-paste', label: `Paste here (${_fmClipboard.paths.length} item${_fmClipboard.paths.length > 1 ? 's' : ''})`, disabled: state._canWrite === false, icon: '<path d="M16 4h2a2 2 0 012 2v14a2 2 0 01-2 2H6a2 2 0 01-2-2V6a2 2 0 012-2h2"/><rect x="8" y="2" width="8" height="4" rx="1"/>', action: () => { fmPaste(); } });
        sep();
    }

    if (!isDir || name !== '..') {
        items.push({ testid: 'fm-ctx-cut', label: selLabel('Cut', `Cut ${selCount} Items`), icon: '<path d="M14.7 6.3a1 1 0 000 1.4l1.6 1.6a1 1 0 001.4 0l3.77-3.77a6 6 0 01-7.94 7.94l-6.91 6.91a2.12 2.12 0 01-3-3l6.91-6.91a6 6 0 017.94-7.94l-3.76 3.76z"/>', action: () => { _closeContextMenu(); fmCutSelected(); } });
        items.push({ testid: 'fm-ctx-copy', label: selLabel('Copy', `Copy ${selCount} Items`), icon: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/>', action: () => { _closeContextMenu(); fmCopySelected(); } });
    }

    items.push({ testid: 'fm-ctx-rename', label: 'Rename\u2026', icon: '<path d="M17 3a2.85 2.83 0 114 4L7.5 20.5 2 22l1.5-5.5z"/>', disabled: state._canWrite === false || selCount !== 1, action: () => _renameItem(name, path) });

    if (isDir && name !== '..') {
        items.push({ testid: 'fm-ctx-open-project', label: 'Open as Project\u2026', icon: '<path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z"/>', action: () => { window.__fmProjectCtx = { path }; window.openApp('editor'); } });
        // Folders have no single-file download endpoint — the NAS builds a ZIP
        // server-side. Without this entry the only way was: select the tile and
        // press the toolbar ZIP button, which users rarely discover.
        items.push({ testid: 'fm-ctx-download-zip', label: 'Download Folder (.zip)', icon: '<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7,10 12,15 17,10"/><line x1="12" y1="15" x2="12" y2="3"/>', action: () => { _closeContextMenu(); fmZipSelected([path]); } });
        sep();
    }

    if (!isDir && name !== '..') {
        sep();
        // Open / Edit options (T-ED) — more ways to open a file by format.
        const _ext = '.' + (path.split('/').filter(Boolean).pop() || '').toLowerCase().split('.').pop();
        items.push({ testid: 'fm-ctx-edit', label: 'Edit\u2026', icon: '<path d="M17 3a2.85 2.83 0 114 4L7.5 20.5 2 22l1.5-5.5z"/>', action: () => openEditorForPath(path) });
        items.push({ testid: 'fm-ctx-preview', label: 'Preview', icon: '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>', action: () => fmShowPreview(path, false) });
        if (_IMAGE_EXTS.has(_ext)) {
            items.push({ testid: 'fm-ctx-view-photos', label: 'View in Photos', icon: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21,15 16,10 5,21"/>', action: () => { window.__fmGalleryCtx = { dir: state.path, files: [{ name, path, is_dir: false }], index: 0 }; _fmOpenGalleryOrPreview(path); } });
        }
        if (_VIDEO_EXTS.has(_ext)) {
            items.push({ testid: 'fm-ctx-play-video', label: 'Play Video', icon: '<polygon points="5,3 19,12 5,21 5,3"/>', action: () => fmOpenVideoPlayer(path) });
        }
        if (_isArchivePath(path)) {
            const archives = _selectedArchivePaths(path);
            const suffix = archives.length > 1 ? ` ${archives.length} Archives` : '';
            const extractIcon = '<path d="M21 8v13H3V8"/><path d="M1 3h22v5H1z"/><path d="M10 12h4"/>';
            items.push({ testid: 'fm-ctx-extract', label: `Extract${suffix} Here`, icon: extractIcon, action: () => _extractArchives(archives, {}) });
            items.push({ testid: 'fm-ctx-extract-to', label: `Extract${suffix} to…`, icon: '<path d="M21 8v13H3V8"/><path d="M1 3h22v5H1z"/><path d="M12 11v6"/><polyline points="9,14 12,17 15,14"/>', action: () => _extractToDialog(archives) });
        }
        sep();
        const _token = localStorage.getItem('token') || '';
        items.push({ testid: 'fm-ctx-download', label: 'Download', icon: '<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7,10 12,15 17,10"/><line x1="12" y1="15" x2="12" y2="3"/>', action: () => _downloadFile(path, _token) });
        // #452 — DSM-style "previous versions": generations stored by Backup Manager.
        items.push({ testid: 'fm-ctx-versions', label: 'Version history…', icon: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>', action: () => { _closeContextMenu(); fmShowFileVersions(path, name); } });
    }

    sep();
    items.push({ testid: 'fm-ctx-favorite', label: _fmIsFavorite(path) ? 'Remove from Favorites' : 'Add to Favorites', icon: '<path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01z"/>', action: () => fmToggleFavorite(path) });
    items.push({ testid: 'fm-ctx-copy-path', label: 'Copy Path', icon: '<path d="M10 13a5 5 0 007.54.54l3-3a5 5 0 00-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 00-7.54-.54l-3 3a5 5 0 007.07 7.07l1.71-1.71"/>', action: () => _copyPathToClipboard(path) });
    items.push({ testid: 'fm-ctx-share-link', label: 'Share link…', icon: '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/>', action: () => { setContext('shared-links', { path }); window.openApp('shared-links'); } });
    items.push({ testid: 'fm-ctx-share-users', label: 'Share with users…', icon: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>', action: () => { openShareDialog({ kind: 'path', resource: path }); } });
    items.push({ testid: 'fm-ctx-properties', label: 'Properties', icon: '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>', action: () => _showProperties(path, isDir) });
    sep();
    // Single-item actions use the exact path the menu was opened on — resolving
    // by name could hit a different file when search results share a name.
    const exactPath = (name !== '..' && state.selected.size === 1) ? [path] : null;
    items.push({ testid: 'fm-ctx-trash', label: selLabel(isDir ? 'Move Folder to Trash' : 'Move File to Trash', `Move ${selCount} Items to Trash`), disabled: state._canWrite === false, icon: '<polyline points="3,6 5,6 21,6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/>', action: () => { _closeContextMenu(); fmDeleteSelected(exactPath); } });
    items.push({ testid: 'fm-ctx-delete', label: selLabel(isDir ? 'Delete Folder Permanently' : 'Delete File Permanently', `Delete ${selCount} Items Permanently`), danger: true, disabled: state._canWrite === false, icon: '<polyline points="3,6 5,6 21,6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/>', action: () => { _closeContextMenu(); fmHardDeleteSelected(exactPath); } });

    _fmBuildContextMenu(e.clientX, e.clientY, items);
}
