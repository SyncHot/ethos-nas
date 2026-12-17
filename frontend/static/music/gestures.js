// EthOS Music PWA — Swipe gestures for rows and the mini bar.
// Split 1:1 out of music.js; behaviour is unchanged.

import { engine } from './player.js';
import { json, tkey } from './api.js';
import * as offline from './offline.js';
import { markEpisodePlayed, toggleLike } from './actions.js';
import { errorText, toast } from './dom.js';
import { renderView } from './nav.js';
import { trackByKey } from './playback.js';
import { store, ui } from './state.js';

export function bindSwipeRows(root) {
    if (!root || root.__swipeRows) return;
    root.__swipeRows = true;
    const EDGE = 24;
    const OPEN = 56;
    let active = null;
    let open = null;
    let startX = 0;
    let startY = 0;
    let axis = null;
    let guardedUntil = 0;

    const closeOpen = () => {
        if (!open) return;
        open.querySelector('.mu-row')?.style.setProperty('transform', '');
        open.classList.remove('dragging');
        open = null;
    };
    const stripWidth = (wrap) => wrap.querySelectorAll('.mu-swipe-act').length * 56;

    root.addEventListener('pointerdown', (event) => {
        const wrap = event.target.closest('.mu-swipe');
        if (!wrap || event.button) return;
        if (event.clientX < EDGE || event.clientX > window.innerWidth - EDGE) return;
        active = wrap;
        startX = event.clientX;
        startY = event.clientY;
        axis = null;
    }, { passive: true });

    root.addEventListener('pointermove', (event) => {
        if (!active) return;
        const dx = event.clientX - startX;
        const dy = event.clientY - startY;
        if (axis === null) {
            if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
            axis = Math.abs(dx) > Math.abs(dy) * 1.2 ? 'x' : 'y';
            if (axis === 'y') { active = null; return; }
            active.classList.add('dragging');
            try { active.setPointerCapture(event.pointerId); } catch { /* unsupported */ }
        }
        if (axis !== 'x') return;
        const row = active.querySelector('.mu-row');
        if (!row) return;
        const limit = stripWidth(active);
        row.style.transform = `translateX(${Math.max(-limit - 20, Math.min(48, dx))}px)`;
    }, { passive: true });

    const finish = (event) => {
        if (!active) return;
        if (axis !== 'x') { active = null; return; }
        const dx = event.clientX - startX;
        const wrap = active;
        const row = wrap.querySelector('.mu-row');
        active = null;
        wrap.classList.remove('dragging');
        guardedUntil = Date.now() + 320;
        if (!row) return;
        if (dx >= OPEN) {
            row.style.transform = '';
            // The strip key and the row key are the same; fall back to the row so a
            // list rendered before indexTracks() ran still resolves its track.
            const key = wrap.dataset.swipeKey || row.dataset.key || '';
            const track = trackByKey(key) || trackByKey(row.dataset.key || '');
            if (track) toggleLike(track).then(() => paintSwipeHearts(key));
            return;
        }
        if (dx <= -OPEN) {
            closeOpen();
            open = wrap;
            row.style.transform = `translateX(${-stripWidth(wrap)}px)`;
            return;
        }
        row.style.transform = '';
    };
    root.addEventListener('pointerup', finish);
    root.addEventListener('pointercancel', () => {
        if (active) active.querySelector('.mu-row')?.style.setProperty('transform', '');
        active = null;
    });
    root.addEventListener('click', (event) => {
        if (Date.now() < guardedUntil) { event.preventDefault(); event.stopPropagation(); return; }
        if (open && !open.contains(event.target)) closeOpen();
    }, true);
}

export function paintSwipeHearts(key) {
    const liked = store.liked.some((item) => tkey(item) === key);
    document.querySelectorAll('[data-act="swipe-like"]').forEach((button) => {
        if (button.dataset.key !== key) return;
        button.textContent = liked ? '♥' : '♡';
        button.classList.toggle('on', liked);
        button.setAttribute('aria-pressed', String(liked));
    });
}

export async function swipeAction(act, key) {
    const track = trackByKey(key);
    if (!track) return;
    if (act === 'swipe-like') {
        await toggleLike(track);
        paintSwipeHearts(key);
        return;
    }
    if (act === 'swipe-queue') {
        engine.addToQueue(track);
        toast('Added to queue');
        return;
    }
    if (act === 'swipe-remove') {
        const playlist = ui.activePlaylist;
        if (!playlist || playlist.read_only) return;
        try {
            await json(`/api/music/playlists/${encodeURIComponent(playlist.id)}/tracks`, {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ key }),
            });
        } catch (error) {
            toast(`Could not remove from the playlist: ${errorText(error)}`, 'error');
            return;
        }
        playlist.tracks = (playlist.tracks || []).filter((item) => tkey(item) !== key);
        toast('Removed from the playlist');
        renderView();
        return;
    }
    if (act === 'swipe-device') {
        offline.downloadTrack(track);
        toast('Downloading to this device…');
        return;
    }
    if (act === 'swipe-played') {
        await markEpisodePlayed(key);
    }
}

export function bindSwipe(el, { onUp = null, onDown = null, ignore = '' } = {}) {
    if (!el || (!onUp && !onDown)) return;
    const THRESHOLD = 60;
    let startY = 0;
    let startX = 0;
    let tracking = false;
    const reset = () => { el.style.opacity = ''; };
    el.addEventListener('touchstart', (event) => {
        if (ignore && event.target.closest(ignore)) { tracking = false; return; }
        const touch = event.touches[0];
        if (!touch) return;
        startY = touch.clientY;
        startX = touch.clientX;
        tracking = true;
    }, { passive: true });
    el.addEventListener('touchmove', (event) => {
        if (!tracking) return;
        const touch = event.touches[0];
        if (!touch) return;
        const dy = touch.clientY - startY;
        const dx = touch.clientX - startX;
        if (Math.abs(dy) > Math.abs(dx) && Math.abs(dy) > 12) {
            el.style.opacity = String(Math.max(0.7, 1 - Math.abs(dy) / 400));
        }
    }, { passive: true });
    el.addEventListener('touchend', (event) => {
        reset();
        if (!tracking) return;
        tracking = false;
        const touch = event.changedTouches[0];
        if (!touch) return;
        const dy = touch.clientY - startY;
        const dx = touch.clientX - startX;
        if (Math.abs(dy) < THRESHOLD || Math.abs(dx) > Math.abs(dy)) return;
        if (dy < 0 && onUp) onUp();
        else if (dy > 0 && onDown) onDown();
    }, { passive: true });
    el.addEventListener('touchcancel', reset, { passive: true });
}
