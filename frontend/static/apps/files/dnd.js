// EthOS NAS — File Manager drag & drop + marquee selection (extracted from
// apps/files.js, #242). Owns the OS-file drag&drop upload zone (_initFmDragDrop),
// the internal item DnD between folders/windows (_initFmItemDnd) and the
// rubber-band (marquee) selection (_initFmMarquee), plus the shared drag state
// (FM_DND_MIME, _fmDragCtx). The import cycle with ../files.js is safe: every
// binding imported from files.js is only read inside function bodies, never at
// module-evaluation time (same pattern as files/archive.js and files/preview.js).
import { apiFetch } from '../../core/api.js';
import { addNotification } from '../../core/notification-center.js';
import {
    _getFmStateForRoot, fmRenderGridItems, fmTrashPaths, fmLoad, fmUploadFiles,
    _fmSyncActionButtons, _fmUpdateSelectionStatus, _fmJoin,
} from '../files.js';

// ── T-FM3: Drag & Drop Upload ────────────────────────────────────────────────

let _fmDragCounter = 0;
const FM_DND_MIME = 'application/x-ethos-fm-items';
let _fmDragCtx = null; // { root } — window where an internal item drag started

function _isInternalFmDrag(e) {
    const types = e.dataTransfer ? Array.from(e.dataTransfer.types || []) : [];
    return types.includes(FM_DND_MIME);
}

function _fmClearDndHighlights() {
    document.querySelectorAll('.fm-drop-target').forEach(el => el.classList.remove('fm-drop-target'));
    document.querySelectorAll('.fm-content.fm-dnd-active').forEach(el => el.classList.remove('fm-dnd-active'));
}

export function _fmItemElFromEvent(e, container) {
    const t = e.target;
    if (!t || !t.closest) return null;
    const el = t.closest('.fm-file-item, .fm-list-row');
    return (el && container.contains(el)) ? el : null;
}

export function _fmIsDirItem(el) {
    return el.getAttribute('data-isdir') === 'true' || el.getAttribute('data-isDir') === 'true';
}

export function _initFmDragDrop(container) {
    if (!container) return;
    const dropZone = container.querySelector('[data-testid="fm-drop-zone"]');
    if (!dropZone) return;

    container.addEventListener('dragenter', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (_isInternalFmDrag(e)) return;
        _fmDragCounter++;
        dropZone.classList.add('fm-drop-active');
    });

    container.addEventListener('dragleave', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (_isInternalFmDrag(e)) return;
        _fmDragCounter--;
        if (_fmDragCounter <= 0) {
            _fmDragCounter = 0;
            dropZone.classList.remove('fm-drop-active');
        }
    });

    container.addEventListener('dragover', (e) => {
        e.preventDefault();
        e.stopPropagation();
    });

    container.addEventListener('drop', async (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (_isInternalFmDrag(e)) return;
        _fmDragCounter = 0;
        dropZone.classList.remove('fm-drop-active');
        const files = Array.from(e.dataTransfer?.files || []);
        if (files.length > 0) {
            // Use existing fmUploadFiles for consistency
            await fmUploadFiles(files);
        }
    });
}

// ── Internal drag & drop: move items between folders / windows ───────────────

export function _initFmItemDnd(container) {
    if (!container) return;
    const contentEl = container.querySelector('.fm-content');
    let lastTargetEl = null;

    const setDropTarget = (el) => {
        if (lastTargetEl === el) return;
        if (lastTargetEl) lastTargetEl.classList.remove('fm-drop-target');
        lastTargetEl = el;
        if (el) el.classList.add('fm-drop-target');
    };

    const resolveDest = (e, state, dropContainer) => {
        let dest = null;
        const itemEl = _fmItemElFromEvent(e, dropContainer);
        if (itemEl && itemEl.getAttribute('data-name') !== '..' && _fmIsDirItem(itemEl)) {
            dest = itemEl.getAttribute('data-path');
        } else {
            const t = e.target;
            const trash = (t && t.closest) ? t.closest('[data-fm-trash]') : null;
            if (trash) return '__trash__';   // drop on the sidebar Trash → move to trash
            const sb = (t && t.closest) ? t.closest('.fm-sidebar-item[data-path]') : null;
            if (sb) dest = sb.dataset.path;
        }
        return (dest && dest.startsWith('/')) ? dest : state.path;
    };

    container.addEventListener('dragstart', (e) => {
        const itemEl = _fmItemElFromEvent(e, container);
        if (!itemEl) return;
        const name = itemEl.getAttribute('data-name');
        if (!name || name === '..') { e.preventDefault(); return; }
        const state = _getFmStateForRoot(container);
        if (!state) return;
        // Grabbing an unselected item selects just it (Nautilus behavior)
        if (!state.selected.has(name)) {
            state.selected.clear();
            state.selected.add(name);
            state._anchorName = name;
            fmRenderGridItems(container);
        }
        const metaByName = new Map();
        container.querySelectorAll('.fm-file-item[data-name], .fm-list-row[data-name]').forEach(el => {
            const n = el.getAttribute('data-name');
            if (n && n !== '..') metaByName.set(n, { path: el.getAttribute('data-path'), is_dir: _fmIsDirItem(el) });
        });
        const items = [...state.selected].map(n => {
            const m = metaByName.get(n);
            return { name: n, path: (m && m.path) || _fmJoin(state.path, n), is_dir: !!(m && m.is_dir) };
        }).filter(i => i.path && i.path.startsWith('/'));
        if (items.length === 0) { e.preventDefault(); return; }
        e.dataTransfer.effectAllowed = 'move';
        try {
            e.dataTransfer.setData(FM_DND_MIME, JSON.stringify(items));
            e.dataTransfer.setData('text/plain', items.map(i => i.name).join('\n'));
        } catch {}
        _fmDragCtx = { root: container };
        requestAnimationFrame(() => {
            container.querySelectorAll('.fm-file-item.selected, .fm-list-row.selected').forEach(el => el.classList.add('fm-dragging'));
        });
    });

    container.addEventListener('dragend', () => {
        setDropTarget(null);
        if (contentEl) contentEl.classList.remove('fm-dnd-active');
        _fmClearDndHighlights();
        if (_fmDragCtx && _fmDragCtx.root === container) _fmDragCtx = null;
    });

    container.addEventListener('dragover', (e) => {
        if (!_isInternalFmDrag(e)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        const itemEl = _fmItemElFromEvent(e, container);
        let target = null;
        const t = e.target;
        const trashEl = (t && t.closest) ? t.closest('[data-fm-trash]') : null;
        if (trashEl) {
            target = trashEl;                       // drop onto Trash → recycle item
        } else if (itemEl && itemEl.getAttribute('data-name') !== '..' && _fmIsDirItem(itemEl)) {
            target = itemEl; // drop INTO this folder
        } else {
            const sb = (t && t.closest) ? t.closest('.fm-sidebar-item[data-path]') : null;
            if (sb) target = sb;
        }
        setDropTarget(target);
        if (contentEl) contentEl.classList.add('fm-dnd-active');
    });

    container.addEventListener('dragleave', (e) => {
        if (!_isInternalFmDrag(e)) return;
        if (e.relatedTarget && container.contains(e.relatedTarget)) return;
        setDropTarget(null);
        if (contentEl) contentEl.classList.remove('fm-dnd-active');
    });

    container.addEventListener('drop', async (e) => {
        if (!_isInternalFmDrag(e)) return;
        e.preventDefault();
        e.stopPropagation();
        // The drop may land in a DIFFERENT fm window than the drag started in
        // (cross-window move). Resolve the container from the event target.
        const dropEl = (e.target && e.target.closest) ? e.target.closest('[data-fm-win]') : null;
        const dropContainer = dropEl || container;
        const raw = e.dataTransfer.getData(FM_DND_MIME);
        setDropTarget(null);
        if (contentEl) contentEl.classList.remove('fm-dnd-active');
        _fmClearDndHighlights();
        let items;
        try { items = JSON.parse(raw || '[]'); } catch { return; }
        if (!Array.isArray(items) || items.length === 0) return;

        const state = _getFmStateForRoot(dropContainer);
        if (!state) return;
        const dest = resolveDest(e, state, dropContainer);

        // Dropped onto the sidebar Trash → soft-delete everything dragged.
        if (dest === '__trash__') {
            const srcRoot = (_fmDragCtx && _fmDragCtx.root) || container;
            const srcState = _getFmStateForRoot(srcRoot);
            if (srcState) srcState.selected.clear();
            _fmClearDndHighlights();
            if (_fmDragCtx && _fmDragCtx.root === container) _fmDragCtx = null;
            // One op-tracked request for the whole drop: single progress card,
            // per-item failure reasons, one confirmation.
            await fmTrashPaths(items.map(it => it.path), srcRoot);
            return;
        }

        // Reject dropping a folder into itself or its own subtree
        for (const it of items) {
            if (it.is_dir && (dest === it.path || dest.startsWith(it.path + '/'))) {
                addNotification('Cannot move a folder into itself', 'error');
                return;
            }
        }
        // Skip items already directly in the destination
        const toMove = items.filter(it => _fmJoin(dest, it.name) !== it.path);
        if (toMove.length === 0) { addNotification('Items are already in this folder', 'info'); return; }

        try {
            const resp = await apiFetch('/api/files/move', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ sources: toMove.map(i => i.path), dest_dir: dest }),
            });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const data = await resp.json();
            if (data.moved === 0 && data.failed > 0) { addNotification('Move failed', 'error'); return; }
            // Refresh source window (clear selection) and destination window
            const srcRoot = (_fmDragCtx && _fmDragCtx.root) || container;
            const srcState = _getFmStateForRoot(srcRoot);
            if (srcState) srcState.selected.clear();
            const rootsToRefresh = new Set([srcRoot, container]);
            for (const r of rootsToRefresh) { if (r) fmLoad(undefined, r); }
        } catch (err) {
            addNotification('Move failed: ' + err.message, 'error');
        } finally {
            _fmClearDndHighlights();
            if (_fmDragCtx && _fmDragCtx.root === container) _fmDragCtx = null;
        }
    });
}

// ── Rubber-band (marquee) selection ──────────────────────────────────────────
// Dragging on empty space selects every item the rectangle touches — the
// interaction every desktop file manager offers and the fastest way to grab a
// group of files without Ctrl-clicking each one.
let _fmMarqueeEndedAt = 0;
// A marquee drag ends with a click on whatever is under the pointer. Swallow it
// in the capture phase so it cannot re-select a single item / clear the result.
document.addEventListener('click', (e) => {
    if (Date.now() - _fmMarqueeEndedAt < 350) { e.stopPropagation(); e.preventDefault(); }
}, true);

export function _initFmMarquee(container) {
    if (!container) return;
    const contentEl = container.querySelector('.fm-content');
    if (!contentEl) return;

    let startX = 0, startY = 0, box = null, active = false;
    let baseSelection = new Set(), snapshots = [], state = null;
    const root = container;

    const reset = () => {
        if (box) { box.remove(); box = null; }
        document.body.style.userSelect = '';
        active = false;
        snapshots = [];
    };

    contentEl.addEventListener('pointerdown', (e) => {
        if (e.pointerType !== 'mouse' || e.button !== 0) return;      // touch scrolls instead
        if (e.ctrlKey || e.metaKey) return;                           // Ctrl-click toggles selection
        if (e.target.closest('.fm-file-item, .fm-list-row, .fm-search-result, .fm-trash-row, .fm-list-table thead, .fm-trash-toolbar, .fm-empty-state')) return;
        const bounds = contentEl.getBoundingClientRect();
        if (e.clientX > bounds.left + contentEl.clientWidth) return;  // ignore scrollbar drags
        state = _getFmStateForRoot(container);
        if (!state) return;
        startX = e.clientX; startY = e.clientY;
        baseSelection = e.shiftKey ? new Set(state.selected) : new Set();
        snapshots = [];
        active = true;

        const onMove = (ev) => {
            if (!active) return;
            const dx = ev.clientX - startX, dy = ev.clientY - startY;
            if (!box && Math.hypot(dx, dy) < 4) return;  // plain click, not a drag
            if (!box) {
                box = document.createElement('div');
                box.className = 'fm-marquee';
                document.body.appendChild(box);
                // Snapshot item rectangles once the gesture really starts.
                contentEl.querySelectorAll('.fm-file-item[data-name], .fm-list-row[data-name]').forEach(el => {
                    const name = el.getAttribute('data-name');
                    if (!name || name === '..') return;
                    snapshots.push({ el, name, rect: el.getBoundingClientRect() });
                });
                document.body.style.userSelect = 'none';
            }
            const left = Math.min(startX, ev.clientX), top = Math.min(startY, ev.clientY);
            const right = Math.max(startX, ev.clientX), bottom = Math.max(startY, ev.clientY);
            box.style.cssText = `left:${left}px;top:${top}px;width:${right - left}px;height:${bottom - top}px`;
            const next = new Set(baseSelection);
            for (const s of snapshots) {
                const r = s.rect;
                const hit = !(r.right < left || r.left > right || r.bottom < top || r.top > bottom);
                if (hit) next.add(s.name);
                s.el.classList.toggle('selected', next.has(s.name));
            }
            state.selected = next;
            _fmUpdateSelectionStatus(root, state);
            _fmSyncActionButtons(root, state);
        };

        const onUp = () => {
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
            if (box) {
                state._anchorName = [...state.selected].pop() || null;
                // The pointerup is followed by a click on the empty background —
                // suppress the click-to-clear so the new selection survives.
                state._marqueeJustDragged = true;
                _fmMarqueeEndedAt = Date.now();
                setTimeout(() => { state._marqueeJustDragged = false; }, 400);
            }
            reset();
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
    });
}
