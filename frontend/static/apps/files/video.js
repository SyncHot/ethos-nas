// EthOS NAS — File Manager video player (extracted from apps/files.js, #235).
// Owns the full-screen player: the _videoPlayer state, fmOpenVideoPlayer,
// prev/next/delete/capture/close, the keyboard handler and the owner-window /
// app-close teardown watchers. The import cycle with ../files.js is safe: every
// binding imported from files.js is only read inside function bodies, never at
// module-evaluation time (same pattern as files/trash.js, files/search.js and
// files/contextmenu.js).
import { apiFetch } from '../../core/api.js';
import { showConfirm as showModalConfirm } from '../../core/modal.js';
import { addNotification } from '../../core/notification-center.js';
import { onAppClose } from '../../core/window-manager.js';
import { delegate } from '../../core/delegate.js';
import { uiIcon } from '../../core/icons.js';
import {
    _getActiveFmRoot, _getFmStateForRoot, _trackFileOp, fmLoad,
    _fmObserveThumbs, _fmPumpThumbs,
} from '../files.js';

// ── Video Player ─────────────────────────────────────────────────
export const _videoPlayer = { open: false, files: [], index: 0, path: '' };

// The overlay is a fixed layer on <body> (`.app-window` has will-change:
// transform, so `position: fixed` inside a window would be window-relative).
// Closing the owning window therefore does NOT remove it — the hidden <video>
// would keep streaming and decoding in the background and slow down every film
// opened afterwards. Watch the window layer and tear the player down when its
// owning window disappears.
let _videoRootObserver = null;

function _watchVideoOwnerWindow(root) {
    if (_videoRootObserver) { _videoRootObserver.disconnect(); _videoRootObserver = null; }
    if (!root) return;
    const layer = document.getElementById('modalOverlay') || document.body;
    _videoRootObserver = new MutationObserver(() => {
        if (!_videoPlayer.open || root.isConnected) return;
        _videoPlayer._needsRefresh = false;   // the window is gone — nothing to refresh
        fmCloseVideoPlayer();
    });
    _videoRootObserver.observe(layer, { childList: true });
}

export function fmOpenVideoPlayer(path) {
    const root = _getActiveFmRoot(); if (!root) return;
    const state = _getFmStateForRoot(root); if (!state) return;
    if (!root.closest('.app-window')) return;

    // Collect video files from current directory
    const _videoExts = ['.mp4','.mkv','.mov','.avi','.webm','.flv','.m4v','.wmv','.ts','.mts'];
    const vids = [];
    root.querySelectorAll('.fm-file-item, .fm-list-row').forEach(el => {
        const p = el.getAttribute('data-path') || '';
        const n = el.getAttribute('data-name') || '';
        const dAttr = el.getAttribute('data-isdir') ?? el.getAttribute('data-isDir');
        if ((dAttr === 'true' || dAttr === true) || !p) return;
        const ex = '.' + p.split('/').filter(Boolean).pop().toLowerCase().split('.').pop();
        if (_videoExts.includes(ex)) vids.push({ name: n, path: p });
    });
    if (!vids.length) { addNotification('No video files in this directory', 'info'); return; }

    const idx = vids.findIndex(v => v.path === path);
    _videoPlayer.open = true;
    _videoPlayer.files = vids;
    _videoPlayer.index = idx >= 0 ? idx : 0;
    _videoPlayer.path = state.path;
    _videoPlayer.root = root;   // refresh this window on close, not the focused one

    // Only one player may exist. Tear down any stray overlay left behind by a
    // closed window: an orphan keeps downloading/decoding its film invisibly.
    document.querySelectorAll('.fm-video-overlay').forEach(el => {
        const v = el.querySelector('video');
        if (v) {
            try { v.pause(); } catch { /* already stopped */ }
            v.removeAttribute('src');
            try { v.load(); } catch { /* detached element */ }
        }
        el.remove();
    });
    _watchVideoOwnerWindow(root);

    const overlay = document.createElement('div');
    overlay.className = 'fm-video-overlay';
    overlay.innerHTML = `
        <div class="fm-video-backdrop" style="position:fixed;inset:0;background:rgba(0,0,0,0.85);z-index:9000;"></div>
        <div class="fm-video-container" style="position:fixed;inset:0;z-index:9001;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:20px 60px;">
            <div class="fm-video-header" style="display:flex;align-items:center;justify-content:space-between;width:100%;max-width:960px;margin-bottom:12px;">
                <span class="fm-video-filename" data-testid="video-player-name" style="color: var(--text-1);font-size:15px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
                <div style="display:flex;gap:8px;align-items:center;">
                    <span data-testid="video-player-counter" style="color: var(--text-2);font-size:13px;"></span>
                    <label data-testid="video-player-left-half" style="display:flex;align-items:center;gap:4px;font-size:12px;color: var(--text-2);cursor:pointer;padding:4px 6px;border-radius:6px;user-select:none;" title="For side-by-side (VR goggles) videos: use only the left half of the frame as the cover, so it doesn't look doubled">
                        <input type="checkbox" id="fm-video-left-half" checked style="accent-color: var(--accent, #3b82f6);"> VR&nbsp;left
                    </label>
                    <button class="btn-ghost" data-testid="video-player-capture" data-action="fm-video-capture" style="font-size:12px;padding:4px 12px;" title="Set the current frame as this video's cover/thumbnail (T)">${uiIcon('camera', 14)} Set Cover</button>
                    <button class="btn-ghost" data-testid="video-player-delete" data-action="fm-video-delete" style="font-size:12px;padding:4px 12px;color:#ef4444;" title="Permanently delete file">${uiIcon('trash', 14)} Delete</button>
                    <button class="btn-ghost" data-testid="video-player-close" data-action="fm-video-close" style="font-size:18px;padding:2px 10px;color: var(--text-2);">${uiIcon('close', 16)}</button>
                </div>
            </div>
            <div style="display:flex;align-items:center;gap:12px;width:100%;max-width:960px;">
                <button class="btn-ghost" data-testid="video-player-prev" data-action="fm-video-prev" style="padding:8px 12px;color: var(--text-2);display:inline-flex;align-items:center;" title="Previous (Left arrow)">${uiIcon('skipPrev', 22)}</button>
                <div style="flex:1;aspect-ratio:16/9;background:#000;border-radius:8px;overflow:hidden;">
                    <video id="fm-video-element" controls autoplay playsinline preload="metadata" style="width:100%;height:100%;"></video>
                </div>
                <button class="btn-ghost" data-testid="video-player-next" data-action="fm-video-next" style="padding:8px 12px;color: var(--text-2);display:inline-flex;align-items:center;" title="Next (Right arrow)">${uiIcon('skipNext', 22)}</button>
            </div>
        </div>`;

    document.body.appendChild(overlay);
    // #212: the overlay is a body-level layer — one delegated listener replaces
    // its inline onclick buttons.
    delegate(overlay, 'click', '[data-action]', {
        'fm-video-capture': () => fmVideoCapture(),
        'fm-video-delete': () => fmVideoDelete(),
        'fm-video-close': () => fmCloseVideoPlayer(),
        'fm-video-prev': () => fmVideoPrev(),
        'fm-video-next': () => fmVideoNext(),
    });
    _videoLoadCurrent();

    // Keyboard handlers
    document.addEventListener('keydown', _videoKeyHandler);
}

function _videoLoadCurrent() {
    if (!_videoPlayer.open || !_videoPlayer.files.length) return;
    const v = _videoPlayer.files[_videoPlayer.index];
    if (!v || !v.path) return;

    const vidEl = document.getElementById('fm-video-element');
    const nameEl = document.querySelector('[data-testid="video-player-name"]');
    const counterEl = document.querySelector('[data-testid="video-player-counter"]');
    const prevBtn = document.querySelector('[data-testid="video-player-prev"]');
    const nextBtn = document.querySelector('[data-testid="video-player-next"]');

    if (!vidEl) return;

    // Validate path: ensure it doesn't contain the filename twice (directory + file name confusion)
    let cleanPath = v.path;
    const parts = cleanPath.split('/').filter(Boolean);
    const lastName = parts.pop() || '';
    if (parts.length > 0 && parts[parts.length - 1] === lastName) {
        // Path ends with duplicated filename — use state.path + filename instead
        cleanPath = (_videoPlayer.path + '/' + lastName).replace(/\/+/g, '/');
    }
    parts.push(lastName); // put back for name extraction below

    // Release the previous stream *before* opening the next one: a lingering
    // 8K range request keeps the NAS disk busy and makes the next film start
    // slowly (the classic "after three films the next one is slow" symptom).
    _videoPlayer._closing = true;
    try { vidEl.pause(); } catch { /* already stopped */ }
    vidEl.removeAttribute('src');
    vidEl.load();
    _videoPlayer._closing = false;

    const token = encodeURIComponent(localStorage.getItem('token') || '');
    vidEl.src = `/api/files/raw?path=${encodeURIComponent(cleanPath)}&token=${token}`;
    vidEl.load();
    vidEl.play().catch(() => {});

    // Handle video load errors gracefully — advance to next or show message, max 3 retries
    _videoPlayer._errorCount = _videoPlayer._errorCount || 0;
    vidEl.onerror = function() {
        // Clearing `src` on close/delete fires `error` too — that is a deliberate
        // teardown, not a broken file, so never report it.
        if (!_videoPlayer.open || _videoPlayer._closing || !vidEl.getAttribute('src')) return;
        _videoPlayer._errorCount++;
        if (_videoPlayer._errorCount > 3) {
            addNotification('Too many video errors, closing player', 'error');
            fmCloseVideoPlayer();
            return;
        }
        addNotification(`Video error — skipping to next`, 'error');
        if (_videoPlayer.index < _videoPlayer.files.length - 1) {
            setTimeout(() => fmVideoNext(), 1000);
        } else {
            fmCloseVideoPlayer();
        }
    };
    // Clear error count on successful load
    vidEl.oncanplay = function() { _videoPlayer._errorCount = 0; };

    if (nameEl) nameEl.textContent = v.name;
    if (counterEl) counterEl.textContent = `${_videoPlayer.index + 1} / ${_videoPlayer.files.length}`;
    if (prevBtn) prevBtn.style.visibility = _videoPlayer.index > 0 ? 'visible' : 'hidden';
    if (nextBtn) nextBtn.style.visibility = _videoPlayer.index < _videoPlayer.files.length - 1 ? 'visible' : 'hidden';
}

function _videoKeyHandler(e) {
    if (!_videoPlayer.open) { document.removeEventListener('keydown', _videoKeyHandler); return; }
    // Don't intercept when typing in input
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
    switch (e.key) {
        case 'ArrowLeft': e.preventDefault(); fmVideoPrev(); break;
        case 'ArrowRight': e.preventDefault(); fmVideoNext(); break;
        case 'Escape': e.preventDefault(); fmCloseVideoPlayer(); break;
        case 'Delete': e.preventDefault(); fmVideoDelete(); break;
        case 't': case 'T': e.preventDefault(); fmVideoCapture(); break;
    }
}

export function fmVideoPrev() {
    if (!_videoPlayer.open || _videoPlayer.index <= 0) return;
    _videoPlayer.index--;
    _videoLoadCurrent();
}

export function fmVideoNext() {
    if (!_videoPlayer.open || _videoPlayer.index >= _videoPlayer.files.length - 1) return;
    _videoPlayer.index++;
    _videoLoadCurrent();
}

export async function fmVideoDelete() {
    if (!_videoPlayer.open || !_videoPlayer.files.length) return;
    const v = _videoPlayer.files[_videoPlayer.index];
    if (!v || !await showModalConfirm('Permanently Delete', `Permanently delete "${v.name}"? This cannot be undone.`)) return;

    // Release the video file handle FIRST so server can delete the file cleanly
    const vidEl = document.getElementById('fm-video-element');
    _videoPlayer._closing = true;
    if (vidEl) {
        try { vidEl.pause(); } catch { /* already stopped */ }
        vidEl.removeAttribute('src');
        vidEl.load();
    }
    _videoPlayer._closing = false;

    (async () => {
        try {
            const resp = await apiFetch('/api/files/delete', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paths: [v.path] })
            });
            if (!resp.ok) { const d = await resp.json().catch(() => ({})); addNotification(d.detail || 'Delete failed', 'error'); return; }
            const { op_id } = await resp.json();
            const result = await _trackFileOp(op_id, 1, 'hard_delete');
            if (!result) return;
            if (result.failed > 0) { addNotification(`Failed to delete "${v.name}"`, 'error'); return; }
            addNotification(`"${v.name}" permanently deleted`, 'success');
        } catch(e) { addNotification(e.message, 'error'); return; }
        // Remove from list, advance to next/prev, DON'T reload grid (spinner would appear over player)
        _videoPlayer.files.splice(_videoPlayer.index, 1);
        if (_videoPlayer.files.length === 0) { fmCloseVideoPlayer(); return; }
        if (_videoPlayer.index >= _videoPlayer.files.length) _videoPlayer.index = _videoPlayer.files.length - 1;
        _videoLoadCurrent();
        _videoPlayer._needsRefresh = true; // mark for refresh on close
    })();
}

let _videoCapturing = false;

export async function fmVideoCapture() {
    if (!_videoPlayer.open || !_videoPlayer.files.length || _videoCapturing) return;
    const v = _videoPlayer.files[_videoPlayer.index];
    if (!v || !v.path) return;
    let t = 0;
    try { const vidEl = document.getElementById('fm-video-element'); if (vidEl && isFinite(vidEl.currentTime)) t = vidEl.currentTime; } catch {}
    let leftHalf = false;
    try { const cb = document.getElementById('fm-video-left-half'); if (cb) leftHalf = !!cb.checked; } catch {}

    _videoCapturing = true;
    addNotification(`Setting cover from frame at ${t.toFixed(1)}s…${leftHalf ? ' (VR left half)' : ''}`, 'info');
    try {
        const resp = await apiFetch('/api/files/video-cover', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: v.path, t, left_half: leftHalf })
        });
        if (!resp.ok) {
            let detail = `HTTP ${resp.status}`;
            try { const d = await resp.json(); if (d.detail) detail = typeof d.detail === 'string' ? d.detail : JSON.stringify(d.detail); } catch {}
            addNotification(`Cover update failed: ${detail}`, 'error');
            return;
        }
        addNotification('Cover updated', 'success');
        _videoPlayer._needsRefresh = true;
    } catch (e) {
        addNotification(e.message, 'error');
    } finally {
        _videoCapturing = false;
    }
}

export function fmCloseVideoPlayer() {
    if (_videoRootObserver) { _videoRootObserver.disconnect(); _videoRootObserver = null; }
    // IMPORTANT: Pause and clear video FIRST before removing from DOM
    const vidEl = document.getElementById('fm-video-element');
    _videoPlayer._closing = true;  // silence the teardown `error` event
    if (vidEl) {
        try { vidEl.pause(); } catch { /* already stopped */ }
        vidEl.removeAttribute('src');
        vidEl.load();
    }
    document.querySelectorAll('.fm-video-overlay').forEach(el => el.remove());
    const needsRefresh = _videoPlayer._needsRefresh;
    const ownerRoot = _videoPlayer.root;
    _videoPlayer.open = false;
    _videoPlayer.files = [];
    _videoPlayer.index = 0;
    _videoPlayer.root = null;
    _videoPlayer._needsRefresh = false;
    _videoPlayer._errorCount = 0;
    _videoPlayer._closing = false;
    document.removeEventListener('keydown', _videoKeyHandler);
    // Resume thumbnails paused for playback (and pick up tiles rendered while
    // the player was open).
    document.querySelectorAll('.fm-container').forEach(c => _fmObserveThumbs(c));
    _fmPumpThumbs();
    // Refresh the file listing only after fully closing (no spinner interference).
    // Use the window the player was opened from — with two File Managers open the
    // "focused" window may be a different one.
    if (needsRefresh && ownerRoot && ownerRoot.isConnected) fmLoad(undefined, ownerRoot);
    else if (needsRefresh) fmLoad();
}

// Last line of defence: closing the Files app must never leave a hidden player
// streaming. (`_notifyClosed` fires only for the last window of the app; the
// root observer covers closing the owner while another Files window stays open.)
onAppClose('files', () => {
    if (!_videoPlayer.open) return;
    if (_videoPlayer.root && _videoPlayer.root.isConnected) return;
    _videoPlayer._needsRefresh = false;
    fmCloseVideoPlayer();
});
