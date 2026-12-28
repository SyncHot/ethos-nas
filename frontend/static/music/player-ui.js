// EthOS Music PWA — Mini/full player paint, queue, sleep timer and engine wiring.
// Split 1:1 out of music.js; behaviour is unchanged.

import { notify } from '../core/notification-center.js';
import { logError } from '../core/logger.js';
import { engine } from './player.js';
import { json, tkey, fmtDur, artUrl, isEpisode, playSrc } from './api.js';
import * as offline from './offline.js';
import { prunePlayedEpisodes } from './actions.js';
import { FALLBACK_ART, els, esc, htmlList, openSheet, promptText, sheetButton, toast } from './dom.js';
import { renderView } from './nav.js';
import { noteNetworkError } from './net.js';
import { trackByKey } from './playback.js';
import { podcastRate, ratePrefs, saveRate, store, trackKind, ui } from './state.js';
import { renderDownloads } from './view-downloads.js';

export const RATE_STEPS = [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3];

export const EQ_PRESETS = {
    flat: { label: 'Flat', bands: [0, 0, 0, 0, 0] },
    bass: { label: 'Bass', bands: [6, 4, 0, -1, -2] },
    vocal: { label: 'Vocal', bands: [-2, 0, 3, 4, 2] },
    treble: { label: 'Treble', bands: [-2, -1, 0, 3, 6] },
};

export const SKIP_BACK_S = 15;

export const SKIP_FWD_S = 30;

export function applyRateFor(track) {
    const prefs = ratePrefs();
    const perPodcast = track && isEpisode(track) ? podcastRate(track.podcast_id || '') : 0;
    const wanted = perPodcast || prefs[trackKind(track)];
    if (wanted && Number(engine.rate) !== wanted) engine.setRate(wanted, { silent: true });
    paintRateChip();
}

export function paintRateChip() {
    if (!els.rate) return;
    const rate = Number(engine.rate) || 1;
    els.rate.textContent = `${String(rate).replace('.', ',')}×`;
    els.rate.classList.toggle('active', Math.abs(rate - 1) > 0.001);
}

export function cycleRate() {
    const current = Number(engine.rate) || 1;
    const at = RATE_STEPS.findIndex((step) => Math.abs(step - current) < 0.001);
    const next = RATE_STEPS[(at + 1) % RATE_STEPS.length];
    engine.setRate(next);
    saveRate(trackKind(engine.current), next);
    paintRateChip();
    toast(next === 1 ? 'Normal speed' : `${next}×`);
}

export function updateMini() {
    const track = engine.current;
    if (!track) { els.mini.hidden = true; return; }
    els.mini.hidden = false;
    const key = tkey(track);
    const art = artUrl(track) || FALLBACK_ART;
    if (els.miniArt.dataset.coverKey !== key) {
        els.miniArt.dataset.coverKey = key;
        els.miniArt.src = art;
        offline.localThumb(key).then((url) => {
            if (url && engine.current && tkey(engine.current) === key) els.miniArt.src = url;
        }).catch(() => {});
    }
    els.miniTitle.textContent = track.title || '';
    // A playback failure replaces the artist line so the mini player never
    // looks like it is playing fine (#378).
    const miniError = ui.playError && ui.playError.key === key ? ui.playError : null;
    els.miniSub.textContent = miniError
        ? miniError.message
        : (track.artist || (isEpisode(track) ? 'Episode' : ''));
    els.mini.classList.toggle('mu-error', !!miniError);
    els.miniPlay.textContent = engine.isPlaying ? '❚❚' : '▶';
    if (els.miniPrev) els.miniPrev.disabled = engine.queue.length < 2;
    if (els.miniNext) els.miniNext.disabled = engine.queue.length < 2;
}

export function paintLoopChips() {
    const loop = engine.abLoop;
    if (els.abA) els.abA.classList.toggle('active', !!loop);
    if (els.abB) {
        els.abB.classList.toggle('active', !!loop);
        els.abB.textContent = loop ? 'A–B ✕' : 'B';
    }
}

export function updatePlayer() {
    const track = engine.current;
    if (!track) return;
    const key = tkey(track);
    const art = artUrl(track) || FALLBACK_ART;
    if (els.playerArt.dataset.coverKey !== key) {
        els.playerArt.dataset.coverKey = key;
        els.playerArt.src = art;
        els.playerBg.style.backgroundImage = `url("${art}")`;
        offline.localThumb(key).then((url) => {
            if (!url || !engine.current || tkey(engine.current) !== key) return;
            els.playerArt.src = url;
            els.playerBg.style.backgroundImage = `url("${url}")`;
        }).catch(() => {});
    }
    els.playerTitle.textContent = track.title || '';
    els.playerSub.textContent = track.artist || (isEpisode(track) ? 'Podcast episode' : '');
    const playError = ui.playError && ui.playError.key === key ? ui.playError : null;
    let label = 'Playing';
    if (track.is_live) label = 'Live radio';
    else if (isEpisode(track)) label = 'Episode';
    if (playError) label = 'Playback failed';
    els.playerLabel.textContent = label;
    els.playerLabel.classList.toggle('mu-error', !!playError);
    els.live.hidden = !track.is_live;
    els.seek.disabled = !!track.is_live;
    els.like.classList.toggle('on', store.liked.some((item) => tkey(item) === tkey(track)));
    els.play.textContent = engine.isPlaying ? '❚❚' : '▶';
    els.shuffle.classList.toggle('on', engine.shuffle);
    els.shuffle.setAttribute('aria-pressed', String(engine.shuffle));
    els.repeat.classList.toggle('on', engine.repeat !== 'off');
    els.repeat.setAttribute('aria-pressed', String(engine.repeat !== 'off'));
    const repeatTitles = { off: 'Repeat off', all: 'Repeat all', one: 'Repeat one track' };
    els.repeat.title = repeatTitles[engine.repeat] || repeatTitles.off;
    const episode = isEpisode(track) && !track.is_live;
    els.skipBack.hidden = !episode;
    els.skipFwd.hidden = !episode;
    els.abA.hidden = !!track.is_live;
    els.abB.hidden = !!track.is_live;
    paintLoopChips();
    paintRateChip();
    updateQueueCount();
    updateMini();
    updateSleepHint();
}

export function updateQueueCount() {
    if (!els.queueCount) return;
    const count = engine.queue.length;
    els.queueCount.textContent = String(count);
    els.queueCount.hidden = count < 1;
}

export function updateProgress({ pos = 0, dur = 0 }) {
    const track = engine.current;
    if (!track) return;
    const live = !!track.is_live;
    const ratio = !live && Number.isFinite(dur) && dur > 0 ? Math.min(1, pos / dur) : 0;
    if (!live && Number.isFinite(dur) && dur > 0) {
        els.seek.max = '1000';
        els.seek.value = String(Math.round(ratio * 1000));
        els.pos.textContent = fmtDur(pos);
        els.dur.textContent = fmtDur(dur);
        els.seek.setAttribute('aria-valuetext', `${fmtDur(pos)} of ${fmtDur(dur)}`);
    } else {
        els.seek.value = '0';
        els.pos.textContent = '0:00';
        els.dur.textContent = live ? 'live' : '0:00';
    }
    // The mini player seeks with the same 0..1000 scale as the full player.
    if (els.miniSeek) {
        els.miniSeek.disabled = live;
        if (document.activeElement !== els.miniSeek) {
            els.miniSeek.value = String(Math.round(ratio * 1000));
        }
        els.miniSeek.setAttribute('aria-valuetext', live ? 'live'
            : `${fmtDur(pos)} of ${fmtDur(dur || 0)}`);
    }
    els.play.textContent = engine.isPlaying ? '❚❚' : '▶';
    els.miniPlay.textContent = engine.isPlaying ? '❚❚' : '▶';
}

export function updateSleepHint() {
    const mode = engine.sleepMode;
    if (mode === 'tracks') {
        els.sleepHint.hidden = false;
        els.sleepHint.textContent = `Sleep timer: after ${engine.sleepTracks} tracks`;
        els.sleep.classList.add('on');
        return;
    }
    if (mode === 'end-of-track') {
        els.sleepHint.hidden = false;
        els.sleepHint.textContent = 'Sleep timer: end of track';
        els.sleep.classList.add('on');
        return;
    }
    if (!engine.sleepMinutes) {
        els.sleepHint.hidden = true;
        els.sleep.classList.remove('on');
        return;
    }
    const left = Math.ceil(engine.sleepLeftMs / 60000);
    els.sleepHint.hidden = false;
    els.sleepHint.textContent = `Sleep timer: ${left} min`;
    els.sleep.classList.add('on');
}

export function renderQueue() {
    const rows = (track, index) => `
        <div class="mu-row${index === engine.index ? ' playing' : ''}" data-act="queue-jump" data-index="${index}" role="button" tabindex="0">
            <span class="mu-row-art" aria-hidden="true"></span>
            <div class="mu-row-main">
                <div class="mu-row-title">${esc(track.title || '')}</div>
                <div class="mu-row-sub">${esc(track.artist || '')}${offline.hasLocal(track) ? ' · offline' : ''}</div>
            </div>
            ${index > 0 ? `<button type="button" class="mu-row-more" data-act="queue-up" data-index="${index}" aria-label="Move up">↑</button>` : ''}
            ${index < engine.queue.length - 1 ? `<button type="button" class="mu-row-more" data-act="queue-down" data-index="${index}" aria-label="Move down">↓</button>` : ''}
            <button type="button" class="mu-row-more" data-act="queue-remove" data-index="${index}" aria-label="Remove from queue">✕</button>
        </div>`;
    // The queue can be a whole 2 000-track playlist — append it in chunks too.
    htmlList(els.queueList, engine.queue, rows, 'The queue is empty.');
    updateQueueCount();
}

export function openPlayer() {
    if (!engine.current) return;
    renderQueue();
    els.player.hidden = false;
    els.player.style.transform = '';
    updatePlayer();
}

export function closePlayer() {
    els.player.hidden = true;
    els.queue.hidden = true;
    els.player.style.transform = '';
}

export function openSleepSheet() {
    const options = [15, 30, 45, 60, 90];
    const nodes = options.map((minutes) => sheetButton(`${minutes} min`, () => {
        engine.setSleepTimer(minutes);
        updateSleepHint();
        toast(`Timer: ${minutes} min`);
    }));
    nodes.push(sheetButton('Koniec the track', () => {
        engine.setSleepTimer('end-of-track');
        updateSleepHint();
        toast('Timer: after this track');
    }));
    nodes.push(sheetButton('Custom value', async () => {
        const value = await promptText('Sleep timer', 'Minuty (5–120)');
        const minutes = Math.max(5, Math.min(120, Number(value) || 0));
        if (!minutes) return;
        engine.setSleepTimer(minutes);
        updateSleepHint();
        toast(`Timer: ${minutes} min`);
    }));
    nodes.push(sheetButton(engine.sleepMode === 'off' ? 'Timer off' : 'Off', () => {
        engine.setSleepTimer(0);
        updateSleepHint();
        toast('Timer off');
    }));
    nodes.push(sheetButton('Po N tracks', async () => {
        const value = await promptText('Timer: after how many tracks?', 'Number of tracks (1–10)');
        const count = Math.max(1, Math.min(10, Number(value) || 0));
        if (!count) return;
        engine.setSleepTimer(0);
        engine.setSleepTracks(count);
        updateSleepHint();
        toast(`Timer: after ${count} tracks`);
    }));
    openSheet('Sleep timer', nodes);
}

/**
 * Fire-and-forget stream warm-up for one track (#731): asks the NAS to resolve
 * its stream URL into ``stream_cache`` so playback starts from a cache hit
 * instead of waiting for a fresh yt-dlp extraction. Metadata + URL only — no
 * audio bytes are downloaded on the server, the device or the NAS.
 */
export function warmTrack(track) {
    if (!track || !track.id || track.is_live || isEpisode(track)) return false;
    if (offline.hasLocal(track) || ui.warmed.has(track.id)) return false;
    ui.warmed.add(track.id);
    if (ui.warmed.size > 50) ui.warmed = new Set([...ui.warmed].slice(-25));
    json(`/api/music/resolve?video_id=${encodeURIComponent(track.id)}`).catch(() => {});
    return true;
}

/** Warm up to ``limit`` tracks (first ones win); returns how many were queued. */
export function warmTracks(tracks, limit = 3) {
    let warmed = 0;
    for (const track of tracks || []) {
        if (warmTrack(track)) warmed += 1;
        if (warmed >= limit) break;
    }
    return warmed;
}

export function warmUpcomingTracks() {
    const queue = engine.queue || [];
    warmTracks(queue.slice(engine.index + 1, engine.index + 3), 2);
}

export function playbackKeys() {
    const keys = [];
    if (engine.current) keys.push(tkey(engine.current));
    for (const track of (engine.queue || [])) keys.push(tkey(track));
    return keys;
}

export function wireEngine() {
    if (ui.engineWired) return;
    ui.engineWired = true;
    engine.on('track', () => {
        ui.playError = null;                 // a new track clears the last failure (#378)
        applyRateFor(engine.current);
        updatePlayer();
        updateMini();
        renderQueue();
        // What is playing (and next) downloads first, and is never evicted.
        offline.prioritise(playbackKeys());
        warmUpcomingTracks();
    });
    engine.on('played', ({ track } = {}) => { if (track) mirrorHistory(track); });
    engine.on('episode-finished', ({ track } = {}) => {
        if (track) prunePlayedEpisodes(track).catch(() => {});
    });
    engine.on('rate', () => paintRateChip());
    engine.on('playing', () => {
        if (engine.isPlaying) ui.playError = null;   // real playback clears the error state
        updatePlayer();
        updateMini();
    });
    engine.on('time', (data) => updateProgress(data || {}));
    engine.on('queue', () => { renderQueue(); offline.prioritise(playbackKeys()); warmUpcomingTracks(); });
    engine.on('mode', () => updatePlayer());
    engine.on('sleep', () => { updateSleepHint(); updatePlayer(); });
    engine.on('skip-missing', ({ count = 0 } = {}) => {
        notify({
            kind: 'warning',
            title: 'Play only from the device',
            message: `Skipped ${count} ${count === 1 ? 'track' : 'tracks'} that are not on the phone.`,
        });
    });
    engine.on('error', async ({ track } = {}) => {
        noteNetworkError();
        const key = track ? tkey(track) : '';
        let message = `Could not play “${track?.title || 'the track'}”. Check your connection and try again.`;
        let probeNote = '';
        // Streaming tracks go through the NAS proxy: probe it once so a missing
        // Music Engine (503 ENGINE_MISSING) surfaces its install instruction
        // instead of the generic “check your connection” (#378).
        if (track && track.id && !track.file_url) {
            try {
                const probe = await fetch(playSrc(track), { method: 'HEAD' });
                probeNote = `probe ${probe.status}`;
                if (probe.status === 503) {
                    const body = await probe.json().catch(() => null);
                    if (body && typeof body.detail === 'string' && body.detail) message = body.detail;
                }
            } catch (error) {
                probeNote = `probe failed (${String(error?.message || error)})`;
            }
        }
        if (!engine.current || tkey(engine.current) === key) {
            ui.playError = { key, message };
            updatePlayer();
            updateMini();
        }
        // One Log Viewer entry per failure (#389) — context only; never the
        // stream URL itself (playSrc carries the JWT via ?token=).
        let source = 'stream';
        if (track?.file_url) source = 'file';
        else if (track && isEpisode(track)) source = 'episode';
        logError('Music playback failed', [
            `id=${track?.id || '?'}`,
            `title=${track?.title || '?'}`,
            `source=${source}`,
            `error=${message}`,
            probeNote,
            `network=${ui.net || (navigator.onLine ? 'unknown' : 'offline')}`,
        ].filter(Boolean).join(' · '));
        notify({ kind: 'error', title: 'Playback failed', message });
    });
}

export function mirrorHistory(track) {
    const key = tkey(track);
    bumpPlays(track);
    const at = ui.historySent.get(key) || 0;
    if (Date.now() - at < 30000) return;
    ui.historySent.set(key, Date.now());
    store.history = [track, ...store.history.filter((item) => tkey(item) !== key)].slice(0, 50);
    if (ui.view === 'home' || ui.view === 'library') renderView();
}

export function bumpPlays(track) {
    const key = tkey(track);
    if (!key) return;
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.plays') || '{}') || {};
        map[key] = (Number(map[key]) || 0) + 1;
        const entries = Object.entries(map).slice(-1000);
        localStorage.setItem('ethos.music.plays', JSON.stringify(Object.fromEntries(entries)));
    } catch { /* private mode */ }
}

export function playsMap() {
    try { return JSON.parse(localStorage.getItem('ethos.music.plays') || '{}') || {}; } catch { return {}; }
}

export function mostPlayed(limit = 8) {
    const counts = playsMap();
    return Object.entries(counts)
        .map(([key, count]) => ({ track: trackByKey(key), count: Number(count) || 0 }))
        .filter((entry) => entry.track && entry.count > 0)
        .sort((a, b) => b.count - a.count)
        .slice(0, limit);
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "toggle-offline-only": async (_target, _act, _key) => {
        engine.setOfflineOnly(!engine.offlineOnly);
        toast(engine.offlineOnly ? 'The queue plays only from the device' : 'The queue may use the network');
        renderDownloads();
        return;
    
    },
    "queue-jump": async (target, _act, _key) => { engine.jumpTo(Number(target.dataset.index)); renderQueue(); 
    },
};
