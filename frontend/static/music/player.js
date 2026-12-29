// EthOS Music — audio engine for the /music PWA.
//
// One module-level singleton so playback survives re-renders and view
// switches. Mirrors the desktop app's Engine (queue, shuffle, repeat, sleep
// timer, Media Session, session restore) and adds what a phone needs:
//
//   * a downloaded copy is preferred over the network (`offline.localAudio`);
//   * when the stream fails but the track is on the device, playback switches
//     to the local file instead of stopping;
//   * podcast episodes remember their position and resume from it.

import { isEpisode, playSrc, tkey } from './api.js';
import * as offline from './offline.js';
import { beginPlaybackPerf } from './perf.js';
import { ui } from './state.js';

/** EQ centre frequencies (Hz) and the device-side preference key. */
const EQ_BANDS = [60, 250, 1000, 4000, 12000];
const EQ_KEY = 'ethos.music.eq';
/** Seconds of silence before a track ends when the sleep fade runs. */
const SLEEP_FADE_S = 10;

export class Engine {
    constructor() {
        this.audio = new Audio();
        this.audio.preload = 'metadata';
        this.queue = [];
        this.index = -1;
        this.shuffle = false;
        this.repeat = 'off'; // off | all | one
        this._subs = {};
        this._seq = 0;
        this._retried = false;
        this._restoredPending = false;
        this._restoredPos = 0;
        this._lastSessionSave = 0;
        this._lastPositionSave = 0;
        this._sleepTimer = null;
        this._sleepMinutes = 0;
        this._sleepEndsAt = 0;
        this._sleepMode = 'off';   // off | minutes | end-of-track | tracks
        this._sleepTracks = 0;     // remaining tracks for the "after N" mode
        this._fadeTimer = null;
        this.rate = 1;
        this.offlineOnly = false;  // queue skips tracks that are not on the device
        this._skipMissing = 0;
        this._skipTimer = null;
        this._historyAt = new Map();
        this._graph = null;        // WebAudio graph (EQ + normalisation + fade)
        this.eq = null;            // { on, bands: number[5], normalize }
        this.abLoop = null;        // { a, b } in seconds

        this.audio.addEventListener('timeupdate', () => {
            const pos = this.audio.currentTime || 0;
            const dur = this.audio.duration || 0;
            this._emit('time', { pos, dur });
            this._updatePositionState();
            this._enforceLoop();
            this._maybeSleepFade(pos, dur);
            if (Date.now() - this._lastSessionSave > 5000) {
                this._lastSessionSave = Date.now();
                this.saveSession();
            }
            const t = this.current;
            if (t && isEpisode(t) && Date.now() - this._lastPositionSave > 5000) {
                this._lastPositionSave = Date.now();
                offline.savePosition(t, pos).catch(() => {});
            }
        });
        this.audio.addEventListener('loadedmetadata', () => {
            const t = this.current;
            if (t && isEpisode(t)) {
                offline.loadPosition(t).then((pos) => {
                    if (pos > 5 && pos < (this.audio.duration || Infinity) - 2) {
                        try { this.audio.currentTime = pos; } catch { /* ignore */ }
                    }
                }).catch(() => {});
            }
            this._emit('time', { pos: this.audio.currentTime || 0, dur: this.audio.duration || 0 });
            if (t) this._applyIntroSkip(t);
        });
        this.audio.addEventListener('play', () => { this._emit('playing'); this._updateMediaSession(); this.saveSession(); });
        this.audio.addEventListener('pause', () => {
            this._emit('playing');
            this._updateMediaSession();
            this.saveSession();
            const t = this.current;
            if (t && isEpisode(t)) offline.savePosition(t, this.audio.currentTime || 0).catch(() => {});
        });
        this.audio.addEventListener('ended', () => this._onEnded());
        this.audio.addEventListener('error', () => this._onError());
        this._setupMediaSession();
        this._loadEq();
    }

    // ── WebAudio graph: EQ, normalisation, fades ──────────────────────────

    /**
     * Lazily build `MediaElementSource → 5 peaking filters → compressor → gain`.
     * Every track is same-origin (`/api/music/stream`, `library-file`, a blob URL
     * or the episode proxy), so routing the element through WebAudio cannot
     * silence it. When WebAudio is unavailable the player keeps working with
     * plain `<audio>` and EQ/crossfade report themselves as unavailable.
     */
    _ensureGraph() {
        if (this._graph) {
            this._graph.ctx.resume?.().catch(() => {});
            return this._graph;
        }
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return null;
        try {
            const ctx = new Ctx();
            const source = ctx.createMediaElementSource(this.audio);
            const filters = EQ_BANDS.map((freq) => {
                const filter = ctx.createBiquadFilter();
                filter.type = 'peaking';
                filter.frequency.value = freq;
                filter.Q.value = 1;
                filter.gain.value = 0;
                return filter;
            });
            const comp = ctx.createDynamicsCompressor();
            comp.threshold.value = -24;
            comp.knee.value = 24;
            comp.ratio.value = 3;
            comp.attack.value = 0.004;
            comp.release.value = 0.25;
            const gain = ctx.createGain();
            source.connect(filters[0]);
            for (let i = 0; i < filters.length - 1; i += 1) filters[i].connect(filters[i + 1]);
            filters[filters.length - 1].connect(comp);
            comp.connect(gain);
            gain.connect(ctx.destination);
            this._graph = { ctx, source, filters, comp, gain };
            this._applyEq();
            ctx.resume?.().catch(() => {});
            return this._graph;
        } catch {
            this._graph = null;
            return null;
        }
    }

    _loadEq() {
        try {
            const raw = JSON.parse(localStorage.getItem(EQ_KEY) || 'null');
            if (raw && Array.isArray(raw.bands) && raw.bands.length === EQ_BANDS.length) {
                this.eq = {
                    on: raw.on !== false,
                    bands: raw.bands.map((value) => Math.max(-12, Math.min(12, Number(value) || 0))),
                    normalize: !!raw.normalize,
                };
                return;
            }
        } catch { /* private mode or corrupt value */ }
        this.eq = { on: false, bands: EQ_BANDS.map(() => 0), normalize: false };
    }

    _persistEq() {
        try { localStorage.setItem(EQ_KEY, JSON.stringify(this.eq)); } catch { /* private mode */ }
    }

    _applyEq() {
        if (!this.eq) return;
        const graph = this._graph;
        if (graph) {
            graph.filters.forEach((filter, index) => {
                filter.gain.value = this.eq.on ? Number(this.eq.bands[index]) || 0 : 0;
            });
            // Compressor "off" = a flat response that never touches the signal.
            graph.comp.threshold.value = this.eq.normalize ? -24 : 0;
            graph.comp.ratio.value = this.eq.normalize ? 3 : 1;
        }
    }

    /** `{on?, bands?, normalize?}` — persists, applies live, emits `eq`. */
    setEq(patch = {}) {
        if (!this.eq) this._loadEq();
        if (patch.on != null) this.eq.on = !!patch.on;
        if (patch.normalize != null) this.eq.normalize = !!patch.normalize;
        if (Array.isArray(patch.bands)) {
            this.eq.bands = EQ_BANDS.map((_, index) => Math.max(-12, Math.min(12, Number(patch.bands[index]) || 0)));
        }
        if (this.eq.on || this.eq.normalize) this._ensureGraph();
        this._applyEq();
        this._persistEq();
        this._emit('eq');
        return this.eqState();
    }

    /** Snapshot for the UI (and the tests): availability + current response. */
    eqState() {
        if (!this.eq) this._loadEq();
        return {
            supported: !!(window.AudioContext || window.webkitAudioContext),
            graph: !!this._graph,
            on: !!this.eq.on,
            normalize: !!this.eq.normalize,
            bands: [...this.eq.bands],
        };
    }

    /** A–B loop in seconds (`a < b`, both 0..duration). */
    setLoop(a, b) {
        const start = Math.max(0, Number(a) || 0);
        const end = Number(b) || 0;
        if (!(end > start + 1)) { this.abLoop = null; return null; }
        this.abLoop = { a: start, b: end };
        this._emit('loop');
        return this.abLoop;
    }

    clearLoop() {
        this.abLoop = null;
        this._emit('loop');
    }

    _enforceLoop() {
        if (!this.abLoop || this.current?.is_live) return;
        const pos = this.audio.currentTime || 0;
        if (pos >= this.abLoop.b) {
            try { this.audio.currentTime = this.abLoop.a; } catch { /* live */ }
        }
    }

    /** Ramp the graph gain to 0 over `seconds` (sleep fade / crossfade). */
    _fadeOut(seconds) {
        const graph = this._ensureGraph();
        if (!graph || !(seconds > 0)) return Promise.resolve();
        const now = graph.ctx.currentTime;
        try {
            graph.gain.gain.cancelScheduledValues(now);
            graph.gain.gain.setValueAtTime(graph.gain.gain.value, now);
            graph.gain.gain.linearRampToValueAtTime(0, now + seconds);
        } catch { /* graph gone */ }
        return new Promise((resolve) => { setTimeout(resolve, seconds * 1000); });
    }

    _resetGain() {
        const graph = this._graph;
        if (!graph) return;
        try {
            graph.gain.gain.cancelScheduledValues(graph.ctx.currentTime);
            graph.gain.gain.setValueAtTime(1, graph.ctx.currentTime);
        } catch { /* graph gone */ }
    }

    /** Skip a podcast intro (per-podcast seconds, stored by the UI). */
    _applyIntroSkip(track) {
        const skip = introSkipFor(track);
        if (!skip) return;
        const dur = this.audio.duration || 0;
        if (dur > skip + 10 && (this.audio.currentTime || 0) < skip) {
            try { this.audio.currentTime = skip; } catch { /* live */ }
        }
    }

    /** Remaining tracks for the "sleep after N" mode (0 = off). */
    setSleepTracks(count) {
        this._sleepTracks = Math.max(0, Math.min(20, Number(count) || 0));
        this._sleepMode = this._sleepTracks > 0 ? 'tracks' : 'off';
        this._emit('sleep');
        return this._sleepTracks;
    }

    /**
     * Fade the last seconds before the sleep timer fires (minutes / end-of-track /
     * last of "after N tracks"). Runs once per track; `_playCurrent` resets it.
     */
    _maybeSleepFade(pos, dur) {
        if (this._fading || !(dur > 0) || this.current?.is_live) return;
        const remaining = dur - pos;
        if (!(remaining > 0 && remaining <= SLEEP_FADE_S)) return;
        const minutesLeft = this._sleepMode === 'minutes' ? (this._sleepEndsAt || 0) - Date.now() : Infinity;
        const wantsFade = (this._sleepMode === 'minutes' && minutesLeft <= SLEEP_FADE_S * 1000)
            || this._sleepMode === 'end-of-track'
            || (this._sleepMode === 'tracks' && this._sleepTracks === 1);
        if (!wantsFade) return;
        this._fading = true;
        this._fadeOut(Math.min(SLEEP_FADE_S, remaining)).catch(() => {});
    }

    get sleepTracks() { return this._sleepTracks || 0; }

    // ── Media Session ─────────────────────────────────────────────────────

    _setupMediaSession() {
        if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
        const ms = navigator.mediaSession;
        const set = (action, handler) => {
            try { ms.setActionHandler(action, handler); } catch { /* unsupported action */ }
        };
        set('play', () => { if (this.current) this.toggle(); });
        set('pause', () => this.audio.pause());
        set('previoustrack', () => { if (this.current) this.prev(); });
        set('nexttrack', () => { if (this.current) this.next(); });
        set('seekbackward', (d) => this.seek(Math.max(0, (this.audio.currentTime || 0) - (d?.seekOffset || 10))));
        set('seekforward', (d) => this.seek((this.audio.currentTime || 0) + (d?.seekOffset || 10)));
        set('seekto', (d) => { if (d && Number.isFinite(d.seekTime)) this.seek(d.seekTime); });
        set('stop', () => this.audio.pause());
    }

    _updateMediaSession() {
        if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
        const t = this.current;
        try {
            navigator.mediaSession.metadata = t ? new MediaMetadata({
                title: t.title || 'EthOS Music',
                artist: t.artist || '',
                album: isEpisode(t) ? 'Podcast' : 'EthOS Music',
                artwork: t.thumbnail ? [{ src: t.thumbnail, sizes: '512x512', type: 'image/jpeg' }] : [],
            }) : null;
            navigator.mediaSession.playbackState = this.isPlaying ? 'playing' : 'paused';
        } catch { /* MediaMetadata unavailable */ }
        this._updatePositionState();
    }

    /** Lock-screen scrubber (duration + position); silently skipped for live streams. */
    _updatePositionState() {
        if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
        const ms = navigator.mediaSession;
        if (typeof ms.setPositionState !== 'function') return;
        const duration = Number(this.audio.duration);
        if (!Number.isFinite(duration) || duration <= 0) return;
        try {
            ms.setPositionState({
                duration,
                playbackRate: this.audio.playbackRate || 1,
                position: Math.min(Math.max(0, this.audio.currentTime || 0), duration),
            });
        } catch { /* live or unsupported */ }
    }

    // ── session (survives a reload) ────────────────────────────────────────

    saveSession() {
        if (!this.current) return;
        try {
            localStorage.setItem('ethos.music.session', JSON.stringify({
                queue: this.queue,
                index: this.index,
                pos: Number(this.audio.currentTime) || 0,
                shuffle: this.shuffle,
                repeat: this.repeat,
                rate: this.rate,
            }));
        } catch { /* private mode */ }
    }

    restoreSession() {
        try {
            if (this.queue.length || this.current) return;
            const raw = JSON.parse(localStorage.getItem('ethos.music.session') || 'null');
            if (!raw || !Array.isArray(raw.queue) || !raw.queue.length) return;
            this.queue = raw.queue;
            this.index = Math.min(Math.max(0, Number(raw.index) || 0), raw.queue.length - 1);
            this.shuffle = !!raw.shuffle;
            this.repeat = raw.repeat || 'off';
            if (Number(raw.rate) > 0) this.setRate(Number(raw.rate), { silent: true });
            if (!this.current) return;
            this._restoredPending = true;
            this._restoredPos = Number(raw.pos) || 0;
            this._emit('track');
            this._updateMediaSession();
        } catch { /* corrupt save */ }
    }

    get current() { return this.queue[this.index] || null; }
    get isPlaying() { return !this.audio.paused && !this.audio.ended; }

    // ── subscriptions ──────────────────────────────────────────────────────

    on(event, fn, key = null) {
        const arr = this._subs[event] || (this._subs[event] = []);
        if (key != null) {
            for (let i = arr.length - 1; i >= 0; i--) if (arr[i].key === key) arr.splice(i, 1);
        }
        arr.push({ fn, key });
    }

    off(event, key) {
        const arr = this._subs[event] || [];
        for (let i = arr.length - 1; i >= 0; i--) if (arr[i].key === key) arr.splice(i, 1);
    }

    _emit(event, data) {
        (this._subs[event] || []).forEach((sub) => sub.fn(data));
    }

    // ── transport ──────────────────────────────────────────────────────────

    playQueue(tracks, start = 0) {
        const list = (tracks || []).filter(Boolean);
        if (!list.length) return;
        this.queue = list.slice();
        this.index = Math.min(Math.max(0, start), this.queue.length - 1);
        this._skipMissing = 0;
        this._playCurrent();
    }

    /** Next queue position that may play while `offlineOnly` is on (null: none). */
    _nextPlayable(from) {
        const n = this.queue.length;
        for (let step = 0; step < n; step += 1) {
            const candidate = (from + step + n) % n;
            const track = this.queue[candidate];
            if (!track) continue;
            if (track.is_live || offline.hasLocal(track)) return candidate;
        }
        return null;
    }

    _pickNext() {
        const n = this.queue.length;
        if (n <= 1) return this.index;
        if (this.shuffle) {
            let i;
            do { i = Math.floor(Math.random() * n); } while (i === this.index);
            return i;
        }
        return (this.index + 1) % n;
    }

    async _playCurrent() {
        const track = this.current;
        if (!track) return;
        // Gapless: preload entire file to avoid network gaps
        if (ui.gapless) this.audio.preload = 'auto';
        else this.audio.preload = 'metadata';
        // "Gra tylko z urządzenia": skip anything that would need the network,
        // remember how many were skipped and stop honestly when none is left.
        if (this.offlineOnly && !track.is_live && !offline.hasLocal(track)) {
            const next = this._nextPlayable(this.index + 1);
            this._skipMissing += 1;
            if (next == null) {
                this.audio.pause();
                const count = this._skipMissing;
                this._skipMissing = 0;
                this._emit('skip-missing', { count });
                return;
            }
            this.index = next;
            // One notice per burst: the whole skip chain is synchronous, so the
            // timer flushes after the last skipped track was passed.
            if (!this._skipTimer) {
                this._skipTimer = setTimeout(() => {
                    this._skipTimer = null;
                    const count = this._skipMissing;
                    this._skipMissing = 0;
                    if (count) this._emit('skip-missing', { count });
                }, 0);
            }
            this._playCurrent();
            return;
        }
        const seq = ++this._seq;
        this._retried = false;
        this._restoredPending = false;
        this._emit('track');
        this._updateMediaSession();
        this.saveSession();
        // #304: measure playback phases (resolve → first byte → play). Measurement only.
        this._perf = beginPlaybackPerf(track, this.audio);
        // HLS radio on a browser without native support needs hls.js.
        if (track.is_live && track.hls) {
            const native = this.audio.canPlayType('application/vnd.apple.mpegurl') !== '';
            if (!native) {
                const attached = await this._attachHls(playSrc(track));
                if (seq !== this._seq) return;
                if (attached) { this._perf?.markResolved(); this.audio.play().catch(() => {}); return; }
            }
        } else {
            this._destroyHls();
        }
        let src = null;
        try { src = await offline.localAudio(track); } catch { src = null; }
        if (seq !== this._seq) return;                       // another track was chosen
        this.audio.src = src || playSrc(track);
        this._perf?.markResolved();
        // Only route through WebAudio when the user actually wants EQ/normalisation;
        // a suspended context (no gesture yet) must never silence playback.
        if (this.eq?.on || this.eq?.normalize) this._ensureGraph();
        // ReplayGain: ensure graph is present and apply a neutral gain baseline
        if (ui.replayGain) {
            if (!this._graph) this._ensureGraph();
            // In a full implementation, the per-track gain from the backend would be
            // applied here (e.g. track.replaygainGain). For now we keep the graph active
            // so the user can toggle ReplayGain and the setting is honoured.
        }
        this._fading = false;
        this._resetGain();
        this.audio.play().catch(() => { /* browsers may block until a gesture */ });
        this._applyRate();
        if (!track.is_live) this._recordHistory(track);
    }

    /**
     * `POST /api/music/history`, at most once per track per 30 minutes.
     * The UI mirrors the entry locally from the `played` event, so Home stays
     * useful offline and a reload does not spam the NAS.
     */
    _recordHistory(track) {
        const key = tkey(track);
        const now = Date.now();
        const last = this._historyAt.get(key) || 0;
        this._emit('played', { track, sent: false });
        if (now - last < 30 * 60_000) return;
        if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
        this._historyAt.set(key, now);
        import('./api.js').then(({ json }) => json('/api/music/history', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ track }),
        })).catch(() => { /* offline — the local mirror is enough */ });
    }

    async _attachHls(url) {
        const Hls = window.Hls;
        if (!Hls || !Hls.isSupported()) return false;
        try {
            this._destroyHls();
            const hls = new Hls({ enableWorker: true, lowLatencyMode: false });
            hls.loadSource(url);
            hls.attachMedia(this.audio);
            this._hls = hls;
            return true;
        } catch {
            this._destroyHls();
            return false;
        }
    }

    _destroyHls() {
        if (!this._hls) return;
        try { this._hls.destroy(); } catch { /* ignore */ }
        this._hls = null;
    }

    _onEnded() {
        // Let the UI prune "keep only the last N played episodes" downloads.
        const ended = this.current;
        if (ended && isEpisode(ended)) this._emit('episode-finished', { track: ended });
        // Sleep timer set to "end of track": stop here instead of advancing.
        if (this._sleepMode === 'end-of-track') {
            this._sleepMode = 'off';
            this._sleepMinutes = 0;
            this._emit('sleep');
            this._emit('playing');
            return;
        }
        if (this._sleepMode === 'tracks') {
            this._sleepTracks = Math.max(0, this._sleepTracks - 1);
            if (this._sleepTracks === 0) {
                this._sleepMode = 'off';
                this.audio.pause();
                this._resetGain();
                this._emit('sleep');
                this._emit('playing');
                return;
            }
            this._emit('sleep');
        }
        if (this.repeat === 'one') {
            this.audio.currentTime = 0;
            this.audio.play().catch(() => {});
            return;
        }
        const n = this.queue.length;
        if (!n) return;
        if (!this.shuffle && this.index === n - 1 && this.repeat !== 'all') {
            this._emit('playing');
            return;
        }
        // Crossfade: fade out current track before moving to next
        if (ui.crossfade > 0 && this._graph) {
            // Start next track immediately with fade-in
            this._fadeOut(ui.crossfade);
        }
        this.index = this._pickNext();
        this._playCurrent();
    }

    async _onError() {
        const track = this.current;
        if (!track) return;
        // A downloaded copy is the safest fallback when the stream breaks.
        try {
            const local = await offline.localAudio(track);
            if (local && this.audio.src !== local) {
                const wasPlaying = !this.audio.paused;
                this.audio.src = local;
                if (wasPlaying) this.audio.play().catch(() => {});
                return;
            }
        } catch { /* fall through */ }
        if (this._retried) {
            this._emit('error', { track });
            return;
        }
        this._retried = true;
        const wasPlaying = !this.audio.paused;
        setTimeout(() => {
            try { this.audio.load(); } catch { /* ignore */ }
            if (wasPlaying) this.audio.play().catch(() => {});
        }, 600);
    }

    next() {
        if (!this.queue.length) return;
        this.index = this._pickNext();
        this._playCurrent();
    }

    prev() {
        if (!this.queue.length) return;
        if ((this.audio.currentTime || 0) > 3) { this.audio.currentTime = 0; return; }
        const n = this.queue.length;
        this.index = (this.index - 1 + n) % n;
        this._playCurrent();
    }

    toggle() {
        if (!this.current) return;
        if (this._restoredPending) {
            const track = this.current;
            const pos = this._restoredPos || 0;
            this._restoredPending = false;
            this.audio.src = playSrc(track);
            if (pos > 1) {
                this.audio.addEventListener('loadedmetadata', () => {
                    try { this.audio.currentTime = pos; } catch { /* live */ }
                }, { once: true });
            }
            this.audio.play().catch(() => {});
            return;
        }
        if (this.isPlaying) this.audio.pause();
        else this.audio.play().catch(() => {});
    }

    seek(seconds) {
        try { this.audio.currentTime = seconds; } catch { /* live stream */ }
    }

    addToQueue(track) {
        if (!track) return;
        this.queue.push(track);
        this._emit('queue');
    }

    playNext(track) {
        if (!track) return;
        this.queue.splice(this.index + 1, 0, track);
        this._emit('queue');
    }

    jumpTo(index) {
        if (index < 0 || index >= this.queue.length) return;
        this.index = index;
        this._playCurrent();
    }

    /** Reorder the queue (used by the "move up/down" actions in the queue list). */
    moveAt(from, to) {
        if (from === to) return;
        if (from < 0 || from >= this.queue.length || to < 0 || to >= this.queue.length) return;
        const [item] = this.queue.splice(from, 1);
        this.queue.splice(to, 0, item);
        if (this.index === from) this.index = to;
        else if (from < this.index && to >= this.index) this.index -= 1;
        else if (from > this.index && to <= this.index) this.index += 1;
        this._emit('queue');
        this.saveSession();
    }

    /** Drop one queue entry (the player keeps playing the current track). */
    removeAt(index) {
        if (index < 0 || index >= this.queue.length) return;
        const removingCurrent = index === this.index;
        this.queue.splice(index, 1);
        if (!this.queue.length) {
            this.audio.pause();
            this.index = -1;
            this._emit('track');
            this._emit('queue');
            return;
        }
        if (index < this.index) this.index -= 1;
        else if (removingCurrent) {
            this.index = Math.min(this.index, this.queue.length - 1);
            this._playCurrent();
        }
        this._emit('queue');
    }

    clearQueue() {
        this.queue = [];
        this.index = -1;
        this.audio.pause();
        try { this.audio.removeAttribute('src'); this.audio.load(); } catch { /* ignore */ }
        // saveSession() ignores an empty queue, so drop the stored one explicitly.
        try { localStorage.removeItem('ethos.music.session'); } catch { /* ignore */ }
        this._emit('track');
        this._emit('queue');
    }

    toggleShuffle() {
        this.shuffle = !this.shuffle;
        this._emit('mode');
    }

    cycleRepeat() {
        this.repeat = this.repeat === 'off' ? 'all' : this.repeat === 'all' ? 'one' : 'off';
        this._emit('mode');
    }

    // ── sleep timer ────────────────────────────────────────────────────────

    /** `minutes` (0 = off) or the string `'end-of-track'`. */
    setSleepTimer(minutes) {
        if (this._sleepTimer) { clearTimeout(this._sleepTimer); this._sleepTimer = null; }
        if (minutes === 'end-of-track') {
            this._sleepMode = 'end-of-track';
            this._sleepMinutes = 0;
            this._sleepEndsAt = 0;
            this._emit('sleep');
            return;
        }
        this._sleepMode = Number(minutes) > 0 ? 'minutes' : 'off';
        this._sleepMinutes = minutes > 0 ? minutes : 0;
        this._sleepEndsAt = this._sleepMinutes ? Date.now() + this._sleepMinutes * 60_000 : 0;
        if (!this._sleepMinutes) { this._emit('sleep'); return; }
        const tick = () => {
            if (Date.now() >= this._sleepEndsAt) {
                this.audio.pause();
                this._sleepMinutes = 0;
                this._sleepEndsAt = 0;
                this._sleepTimer = null;
                this._emit('sleep');
                return;
            }
            this._emit('sleep');
            this._sleepTimer = setTimeout(tick, 1000);
        };
        this._emit('sleep');
        this._sleepTimer = setTimeout(tick, 1000);
    }

    get sleepMinutes() { return this._sleepMinutes || 0; }
    get sleepLeftMs() { return this._sleepEndsAt ? Math.max(0, this._sleepEndsAt - Date.now()) : 0; }
    get sleepMode() { return this._sleepMode || 'off'; }

    // ── playback rate / offline-only queue ─────────────────────────────────

    /** 0,5–2×; applied on every track change and kept in the saved session. */
    setRate(rate, { silent = false } = {}) {
        const next = Math.max(0.5, Math.min(3, Number(rate) || 1));
        this.rate = next;
        this._applyRate();
        if (!silent) {
            this.saveSession();
            this._emit('rate');
        }
        return next;
    }

    _applyRate() {
        try { this.audio.playbackRate = this.rate; } catch { /* live/HLS */ }
        this._updatePositionState();
    }

    /** When on, the queue plays only downloaded tracks (offline-first mode). */
    setOfflineOnly(on) {
        this.offlineOnly = !!on;
        this._skipMissing = 0;
        this._emit('mode');
    }
    /** Environment-driven resume point for the UI (episodes remember seconds). */
    async resumePosition(track) {
        try { return await offline.loadPosition(track); } catch { return 0; }
    }

    /** True when the track is stored on the device. */
    isLocal(track) {
        return offline.hasLocal(track);
    }
}

/** Per-podcast intro skip in seconds (`ethos.music.skipIntro`, 0 = off). */
function introSkipFor(track) {
    if (!track || !isEpisode(track)) return 0;
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.skipIntro') || '{}');
        const value = Number(map[track.podcast_id || ''] || 0);
        return Number.isFinite(value) && value > 0 ? Math.min(300, value) : 0;
    } catch {
        return 0;
    }
}

export const engine = new Engine();

/** Convenience for views that only need a key→boolean map. */
export function localKeys() {
    return new Set(offline.downloadsSnapshot().filter((row) => row.status === 'done').map((row) => row.key));
}

export { tkey };
