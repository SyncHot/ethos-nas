// EthOS NAS — File Manager keyboard shortcuts & type-ahead (#246, slice 7 of #240).
// Extracted verbatim from apps/files.js: arrow-key item navigation, type-ahead
// name search and the global shortcut map (F2/F5/Delete/Ctrl+C/X/V/Z/A/D/L,
// Ctrl+Shift+N, "/", "?", Space, Alt+←/→, Enter, Escape). This module registers
// the document-level keydown listener as a side effect; apps/files.js imports
// it for that registration.
//
// Cycle note: like the sibling modules, every binding from ../files.js and the
// other files/*.js modules is only read inside function bodies, so the import
// cycle (files.js ↔ keyboard.js) is safe. _fmIsDirItem comes from ./dnd.js —
// the Enter-key handler referenced it without an import (latent ReferenceError
// since #242); #246 fixes that by exporting it there.
import { openWindows } from '../../core/window-manager.js';
import { _videoPlayer } from './video.js';
import { _fmIsDirItem } from './dnd.js';
import { fmRenameSelected, fmCopySelected, fmCutSelected, fmPaste, fmUndoLastOp } from './ops.js';
import { fmShowShortcuts, fmToggleQuickLook } from './preview.js';
import { fmToggleCurrentFolderFavorite } from './sidebar.js';
import { fmRefresh, fmStartPathEdit, fmNavigateBack, fmNavigateForward } from './navigation.js';
import {
    _getFmStateForRoot, fmRenderGridItems, fmGoUp, fmHardDeleteSelected,
    fmDeleteSelected, fmNewFolder, fmNewFile, fmSelectAll, fmOpenItem,
} from '../files.js';

// ── Keyboard item navigation & type-ahead ────────────────────────────────────
// Arrow keys move a single selection through the listing (Shift extends it) and
// typing a name prefix jumps to the first match — both standard file-manager
// behaviours that were missing (only Enter / Escape were handled before).
let _fmTypeBuf = '';
let _fmTypeTimer = null;

function _fmNavigableItems(root) {
    return [...root.querySelectorAll('.fm-content .fm-file-item[data-name], .fm-content .fm-list-row[data-name]')]
        .filter(el => { const n = el.getAttribute('data-name'); return n && n !== '..'; });
}

function _fmGridColumnCount(items) {
    if (!items.length) return 1;
    const top = items[0].getBoundingClientRect().top;
    let n = 0;
    for (const el of items) {
        if (Math.abs(el.getBoundingClientRect().top - top) < 2) n++;
        else break;
    }
    return Math.max(1, n);
}

function _fmSelectOnlyElement(root, state, el, additive) {
    const name = el.getAttribute('data-name');
    if (!name) return;
    if (additive) state.selected.add(name);
    else { state.selected.clear(); state.selected.add(name); }
    state._anchorName = name;
    fmRenderGridItems(root);
    try { el.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch { /* jsdom / old browser */ }
}

// ── Keyboard Shortcuts ──

/** Focus the toolbar search box ( "/" shortcut ). */
function _fmFocusSearch(root) {
    const input = root && root.querySelector('.fm-search-input');
    if (input) { input.focus(); input.select(); }
}

function fmHandleKeyboard(e) {
    const tag = e.target.tagName; if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    // A modal dialog owns the keyboard while it is open (Delete/Esc must not
    // reach the listing behind it).
    if (e.defaultPrevented) return;
    if (document.querySelector('.ethos-modal-overlay, .unified-confirm-overlay')) return;
    // This is a document-level handler — only act when focus is inside a Files window.
    // Never steal shortcuts from other apps' windows (e.g. Terminal's Ctrl+C/Ctrl+V),
    // and never from the desktop: a click on empty wallpaper left targetWin null and
    // Shift+Delete then permanently deleted files in the last focused Files window.
    const targetWin = e.target.closest('.app-window');
    if (!targetWin) return;
    {
        const w = openWindows.get(targetWin.id);
        if (!w || w.appId !== 'files') return;
    }
    // Enter/Space on a focused toolbar button should activate the button, not the file manager
    if ((e.key === 'Enter' || e.key === ' ') && tag === 'BUTTON') return;
    // Don't process FM keyboard shortcuts when video player is open
    if (_videoPlayer.open) return;
    let afw = null; let afwZ = -1; for (const [k, v] of openWindows.entries()) {
        if (v.appId === 'files' && !v.element.classList.contains('minimized') && v.zIndex > afwZ) { afw = v; afwZ = v.zIndex; }
    }
    if (!afw) return;
    const winEl = afw.element;

    // ── Arrow-key item navigation + type-ahead ──────────────────────────────
    // Only in a real directory listing (not Trash / search results) and when no
    // modifier is held (Alt+Left/Right stays browser-style history navigation).
    const navRoot = winEl.querySelector('.fm-container');
    const navState = navRoot ? _getFmStateForRoot(navRoot) : null;
    if (navState && !navState._inTrash && !navState._searchTerm && !e.altKey && !e.ctrlKey && !e.metaKey) {
        const items = _fmNavigableItems(navRoot);
        if (items.length > 0) {
            const names = items.map(el => el.getAttribute('data-name'));
            const cur = names.findIndex(n => navState.selected.has(n));

            if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(e.key)) {
                if (navState.viewMode === 'grid' || e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                    e.preventDefault();
                    const cols = _fmGridColumnCount(items);
                    let delta = 0;
                    if (e.key === 'ArrowDown') delta = navState.viewMode === 'list' ? 1 : cols;
                    else if (e.key === 'ArrowUp') delta = navState.viewMode === 'list' ? -1 : -cols;
                    else if (e.key === 'ArrowLeft') delta = -1;
                    else if (e.key === 'ArrowRight') delta = 1;
                    const next = cur < 0
                        ? (delta < 0 ? items.length - 1 : 0)
                        : Math.max(0, Math.min(items.length - 1, cur + delta));
                    _fmSelectOnlyElement(navRoot, navState, items[next], e.shiftKey);
                    return;
                }
            }
            if (e.key === 'Home' || e.key === 'End') {
                e.preventDefault();
                _fmSelectOnlyElement(navRoot, navState, e.key === 'Home' ? items[0] : items[items.length - 1], e.shiftKey);
                return;
            }
            // Type-ahead: a printable character without modifiers jumps to the
            // first item whose name starts with the typed prefix. "/" and "?"
            // are reserved for the search box and the shortcut sheet.
            if (e.key.length === 1 && e.key !== ' ' && e.key !== '/' && e.key !== '?') {
                _fmTypeBuf += e.key.toLowerCase();
                clearTimeout(_fmTypeTimer);
                _fmTypeTimer = setTimeout(() => { _fmTypeBuf = ''; }, 800);
                const match = items.find(el => (el.getAttribute('data-name') || '').toLowerCase().startsWith(_fmTypeBuf));
                if (match) { e.preventDefault(); _fmSelectOnlyElement(navRoot, navState, match, false); }
                return;
            }
        }
    }

    // Normalise single-character keys: with Shift held, `e.key` is uppercase
    // ("N" for Ctrl+Shift+N) and would never match the lowercase switch cases.
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    switch (key) {
        case 'Backspace': if (!e.ctrlKey && !e.metaKey) { e.preventDefault(); fmGoUp(); } break;
        case 'Delete':
            e.preventDefault();
            if (e.shiftKey) fmHardDeleteSelected();  // Shift+Del = permanent
            else fmDeleteSelected();                 // Del = move to trash (reversible)
            break;
        case 'F2': e.preventDefault(); fmRenameSelected(); break;  // F2 triggers inline rename
        case 'F5': e.preventDefault(); fmRefresh(); break;         // F5 refreshes the file list
        case 'n': if ((e.ctrlKey || e.metaKey)) { e.preventDefault(); if (e.shiftKey) fmNewFolder(); else fmNewFile(); } break;
        case 'l': if (e.ctrlKey || e.metaKey) { e.preventDefault(); fmStartPathEdit(); } break;  // editable path
        case '/': if (!e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); _fmFocusSearch(winEl.querySelector('.fm-container')); } break;
        case '?': e.preventDefault(); fmShowShortcuts(); break;          // shortcut cheat sheet
        case 'F1': e.preventDefault(); fmShowShortcuts(); break;
        case ' ': e.preventDefault(); fmToggleQuickLook(); break;         // Space = Quick Look
        case 'c': if (e.ctrlKey || e.metaKey) { e.preventDefault(); fmCopySelected(); } break;
        case 'x': if (e.ctrlKey || e.metaKey) { e.preventDefault(); fmCutSelected(); } break;
        case 'v': if (e.ctrlKey || e.metaKey) { e.preventDefault(); fmPaste(); } break;
        case 'z': if ((e.ctrlKey || e.metaKey) && !e.shiftKey) { e.preventDefault(); fmUndoLastOp(); } break;  // undo last move/rename (#45)
        case 'a': if ((e.ctrlKey || e.metaKey) && !e.shiftKey) { e.preventDefault(); fmSelectAll(); } break;
        case 'd': if (e.ctrlKey || e.metaKey) { e.preventDefault(); fmToggleCurrentFolderFavorite(); } break;
        case 'ArrowLeft': if (e.altKey) { e.preventDefault(); fmNavigateBack(); } break;
        case 'ArrowRight': if (e.altKey) { e.preventDefault(); fmNavigateForward(); } break;
        case 'Enter': {
            // Open the selected item — keyboard parity with double-click
            const root = winEl.querySelector('.fm-container');
            const st = _getFmStateForRoot(root);
            if (st && st.selected.size === 1) {
                e.preventDefault();
                const name = [...st.selected][0];
                if (name === '..') { fmGoUp(); break; }
                const el = root.querySelector(`.fm-file-item[data-name="${CSS.escape(name)}"], .fm-list-row[data-name="${CSS.escape(name)}"]`);
                const isDir = el ? _fmIsDirItem(el) : false;
                fmOpenItem(name, isDir);
            }
            break;
        }
        case 'Escape': {
            _fmTypeBuf = '';  // reset the type-ahead prefix
            // Clear selection in the focused window (don't close the window)
            const root = winEl.querySelector('.fm-container');
            const st = _getFmStateForRoot(root);
            if (st) {
                // Only steal Escape if the window is actually focused/visible
                if (st.selected.size > 0) {
                    e.preventDefault();
                    st.selected.clear();
                    st._anchorName = null;
                    fmRenderGridItems();
                }
            }
            break;
        }
    }
}

// Document-level shortcut handler — registered once when this module loads.
document.addEventListener('keydown', fmHandleKeyboard);
