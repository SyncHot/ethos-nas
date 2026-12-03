// EthOS Music — standalone phone PWA at /music.
//
// The only mobile Music client: it replaces the EthOS Music Android APK. The
// desktop keeps its windowed package; both talk to the same /api/music/*
// endpoints, so likes, playlists, history and podcast subscriptions stay in
// sync across devices.
//
// Rules shared with every app: toasts come from core/notification-center.js,
// long work reports through core/progress.js, diagnostics through
// core/logger.js. Device downloads live in ./offline.js (IndexedDB Blobs);
// playback lives in ./player.js.

import { getToken, setToken, getCurrentClaims, apiFetch } from '../core/api.js';
import { notify } from '../core/notification-center.js';
// The phone page shows download progress per row; the desktop task panel would
// float over the PWA, so progress.js is told not to mount it.
window.__ethosProgressNoPanel = true;

import { startTask } from '../core/progress.js';
import { logError, logWarn, setLogContext } from '../core/logger.js';
import '../core/error-reporter.js';
import { engine } from './player.js';
import * as offline from './offline.js';
import { json, tkey, fmtDur, fmtBytes, artUrl, isEpisode, sha16, downloadSrc, withToken } from './api.js';

setLogContext({ app: 'music' });

const $ = (id) => document.getElementById(id);

const els = {
    login: $('mu-login'),
    loginForm: $('mu-login-form'),
    loginError: $('mu-login-error'),
    app: $('mu-app'),
    net: $('mu-net'),
    banner: $('mu-banner'),
    install: $('mu-install'),
    menuBtn: $('mu-menu-btn'),
    menu: $('mu-menu'),
    content: $('mu-content'),
    nav: $('mu-nav'),
    mini: $('mu-mini'),
    miniArt: $('mu-mini-art'),
    miniTitle: $('mu-mini-title'),
    miniSub: $('mu-mini-sub'),
    miniPlay: $('mu-mini-play'),
    miniPrev: $('mu-mini-prev'),
    miniNext: $('mu-mini-next'),
    miniSeek: $('mu-mini-seek'),
    player: $('mu-player'),
    playerBg: $('mu-player-bg'),
    playerArt: $('mu-player-art'),
    playerTitle: $('mu-player-title'),
    playerSub: $('mu-player-sub'),
    playerLabel: $('mu-player-label'),
    pos: $('mu-pos'),
    dur: $('mu-dur'),
    seek: $('mu-seek'),
    live: $('mu-player-live'),
    like: $('mu-player-like'),
    shuffle: $('mu-shuffle'),
    repeat: $('mu-repeat'),
    play: $('mu-play'),
    sleep: $('mu-sleep'),
    sleepHint: $('mu-sleep-hint'),
    rate: $('mu-rate'),
    skipBack: $('mu-skip-back'),
    skipFwd: $('mu-skip-fwd'),
    abA: $('mu-ab-a'),
    abB: $('mu-ab-b'),
    queue: $('mu-queue'),
    queueList: $('mu-queue-list'),
    queueCount: $('mu-queue-count'),
    sheet: $('mu-sheet'),
    sheetTitle: $('mu-sheet-title'),
    sheetBody: $('mu-sheet-body'),
};

const CATEGORIES = [
    { name: 'Polskie hity', query: 'polskie hity 2025', color: '#e13300' },
    { name: 'Polski rap', query: 'polski rap', color: '#d80073' },
    { name: 'Disco polo', query: 'disco polo klasyki', color: '#8d67ab' },
    { name: 'Rock', query: 'polski rock klasyka', color: '#da2b60' },
    { name: 'Elektronika', query: 'polska muzyka elektroniczna', color: '#148a08' },
    { name: 'Jazz', query: 'polski jazz', color: '#f5a800' },
    { name: 'Klasyka', query: 'muzyka klasyczna chopin', color: '#537eec' },
    { name: 'Podcasty', query: 'kryminał', color: '#b0c4de' },
];

const HISTORY_KEY = 'ethos.music.searchHistory';
const HISTORY_MAX = 12;
const THEME_KEY = 'ethos.music.theme';
const RATE_KEY = 'ethos.music.rate';
const PODCAST_AUTO_KEY = 'ethos.music.podcastAuto';
const PODCAST_AUTO_LIMIT = 5;
const RATE_STEPS = [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3];
const EQ_PRESETS = {
    flat: { label: 'Płasko', bands: [0, 0, 0, 0, 0] },
    bass: { label: 'Bas', bands: [6, 4, 0, -1, -2] },
    vocal: { label: 'Wokal', bands: [-2, 0, 3, 4, 2] },
    treble: { label: 'Góra', bands: [-2, -1, 0, 3, 6] },
};
const SKIP_BACK_S = 15;
const SKIP_FWD_S = 30;
const NET_PROBE_MS = 30000;
const NET_RETRY_MS = 5000;
// Backed by the server as a real playlist (id "liked"); the heart is just a
// shortcut for adding/removing a track there, which also makes it download.
const LIKED_PLAYLIST_ID = 'liked';
const LIKED_PLAYLIST_NAME = 'Polubione';

const store = {
    liked: [],
    playlists: [],
    history: [],
    podcasts: { subscribed: [], episodes: {} },
    sharedPlaylists: [],
    radioFavorites: [],
    radioRecents: [],
    loaded: false,
};

const ui = {
    view: 'home',
    trackIndex: new Map(),
    searchSeq: 0,
    suggestSeq: 0,
    searchState: null,
    queueContext: { tracks: [], key: '' },
    stations: null,
    stationCategories: [],
    searchStations: [],
    podcastCatalog: null,
    activePodcast: null,
    podcastFailedId: null,
    activePlaylist: null,
    installPrompt: null,
    wired: false,
    engineWired: false,
    localOnly: false,
    dlFilter: 'all',
    dlQuery: '',
    dlSort: 'recent',
    searchFilter: 'all',
    net: 'online',          // online | nas-down | offline
    libTab: 'playlists',    // playlists | server
    server: { items: [], query: '', loading: false, loadingMore: false, total: 0, offset: 0 },
    historySent: new Map(),
    verify: null,           // last "Sprawdź pobrane" result
    errors: [],             // ring of network failures for the diagnostics view
    warmed: new Set(),      // video ids whose stream URL is already being resolved
    diagReport: '',
    appVersion: '',
    markerA: null,          // A–B loop start (seconds)
    eqPreset: 'flat',
    plQuery: '',
};

// ── helpers ────────────────────────────────────────────────────────────────

function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}

function toast(message, kind = 'info') {
    try { notify({ kind, message }); } catch { /* host missing */ }
}

function errorText(error) {
    return error?.detail || error?.message || 'Nie udało się wykonać operacji';
}

function apiPost(path, body) {
    return json(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
}

function nowGreeting() {
    const hour = new Date().getHours();
    if (hour < 12) return 'Dzień dobry';
    if (hour < 18) return 'Dobry dzień';
    return 'Dobry wieczór';
}

function trackDuration(track) {
    return Number(track?.duration || track?.dur || 0);
}

/**
 * Rows appended in chunks as the scroll reaches the sentinel.
 *
 * A 2 000-track playlist used to be one `innerHTML` assignment: the tap blocked
 * for ~800 ms while the browser parsed 14 000 nodes. Only the first screen is
 * on display anyway, so the rest arrives when the user gets there.
 * `renderItem` returns the row markup, `emptyText` is shown for no matches.
 */
const LIST_CHUNK = 120;

function htmlList(box, items, renderItem, emptyText = '') {
    if (!box) return;
    box.innerHTML = '';
    if (!items.length) { box.innerHTML = emptyHtml(emptyText); return; }
    if (typeof IntersectionObserver !== 'function') {
        box.innerHTML = items.map((item, index) => renderItem(item, index)).join('');
        hydrateCovers(box);
        return;
    }
    const sentinel = document.createElement('div');
    sentinel.className = 'mu-list-more';
    sentinel.dataset.listMore = '1';
    box.appendChild(sentinel);
    let shown = 0;
    const append = () => {
        const start = shown;
        const end = Math.min(items.length, start + LIST_CHUNK);
        const frag = document.createElement('div');
        frag.innerHTML = items.slice(start, end).map((item, offset) => renderItem(item, start + offset)).join('');
        hydrateCovers(frag);
        sentinel.before(...frag.childNodes);
        shown = end;
        if (shown >= items.length) { sentinel.remove(); observer.disconnect(); }
    };
    const observer = new IntersectionObserver((entries) => {
        if (!sentinel.isConnected) { observer.disconnect(); return; }
        if (entries.some((entry) => entry.isIntersecting)) append();
    }, { rootMargin: '600px' });
    append();
    observer.observe(sentinel);
}

function indexTracks(tracks) {
    (tracks || []).forEach((track) => { if (track) ui.trackIndex.set(tkey(track), track); });
}

function trackByKey(key) {
    return ui.trackIndex.get(key) || null;
}

/** The list a tapped row belongs to, so "next" keeps playing the album/list. */
function setQueueContext(tracks, currentKey = '') {
    ui.queueContext = {
        tracks: (tracks || []).filter((track) => track && !track.is_live),
        key: currentKey || '',
    };
}

/** Replace remote artwork with the offline copy once it exists. */
async function hydrateCovers(root = document) {
    // Skip images already resolved: re-rendering the same card must not hit
    // IndexedDB again (QA-001, tab-switch budget).
    const images = [...root.querySelectorAll('img[data-cover-key]:not([data-cover-done])')];
    if (!images.length) return;
    await Promise.all(images.map(async (img) => {
        const url = await offline.localThumb(img.dataset.coverKey).catch(() => null);
        if (!img.isConnected) return;
        img.dataset.coverDone = '1';
        if (url) img.src = url;
    }));
}

function searchHistory() {
    try {
        const raw = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
        return Array.isArray(raw) ? raw.slice(0, HISTORY_MAX) : [];
    } catch { return []; }
}

function pushSearchHistory(query) {
    const q = String(query || '').trim();
    if (!q) return;
    const next = [q, ...searchHistory().filter((item) => item.toLowerCase() !== q.toLowerCase())].slice(0, HISTORY_MAX);
    try { localStorage.setItem(HISTORY_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

// ── podcast auto-download (device setting per subscription) ────────────────
// Like the playlist mirror, but per subscription and never automatic for the
// whole archive: enabling it downloads the newest few, and every later feed
// refresh queues only what is not on the device yet.

function podcastAutoIds() {
    try {
        const raw = JSON.parse(localStorage.getItem(PODCAST_AUTO_KEY) || '[]');
        if (Array.isArray(raw)) return new Set(raw.map(String));
        return new Set(Object.keys(raw || {}));
    } catch { return new Set(); }
}

function isPodcastAuto(podcastId) {
    return !!podcastId && podcastAutoIds().has(String(podcastId));
}

function setPodcastAuto(podcastId, on) {
    const ids = podcastAutoIds();
    if (on) ids.add(String(podcastId));
    else ids.delete(String(podcastId));
    try { localStorage.setItem(PODCAST_AUTO_KEY, JSON.stringify([...ids])); } catch { /* private mode */ }
}

/** Queue the newest episodes of an auto-download subscription. */
function syncPodcastDownloads(podcastId, episodes, { limit = PODCAST_AUTO_LIMIT } = {}) {
    if (!podcastId || !isPodcastAuto(podcastId)) return 0;
    let queued = 0;
    for (const episode of (episodes || [])) {
        if (!episode) continue;
        if (offline.rowFor(episode) || offline.hasLocal(episode)) continue;
        offline.downloadEpisode(episode);
        queued += 1;
        if (queued >= limit) break;
    }
    if (queued) toast(`${queued} nowych odcinków w kolejce pobierania`);
    return queued;
}

/** On start: apply the preference to every cached subscription feed. */
function syncAllPodcastDownloads() {
    const ids = podcastAutoIds();
    if (!ids.size) return;
    (store.podcasts.subscribed || []).forEach((podcast) => {
        if (!ids.has(String(podcast.id))) return;
        const episodes = store.podcasts.episodes?.[podcast.id] || [];
        syncPodcastDownloads(podcast.id, episodes);
    });
}

// ── reachability (online | nas-down | offline) ─────────────────────────────
// `navigator.onLine` only knows about the link. A NAS that rebooted answers
// nothing while the phone still has Wi-Fi, so a failed request downgrades to
// `nas-down` and a cheap probe (`/api/system/status`) upgrades it again.

let _probeTimer = null;

function netLabel() {
    if (ui.net === 'offline') return 'Offline';
    if (ui.net === 'nas-down') return 'NAS nieosiągalny';
    return 'Online';
}

function renderBanner() {
    const el = els.banner;
    if (!el) return;
    if (ui.net === 'online') { el.hidden = true; el.innerHTML = ''; return; }
    const text = ui.net === 'offline'
        ? 'Brak sieci — grasz to, co jest na telefonie.'
        : 'NAS nie odpowiada — nowe utwory i playlisty są chwilowo niedostępne.';
    el.dataset.kind = ui.net;
    el.innerHTML = `
        <span class="mu-banner-text">${esc(text)}</span>
        <button type="button" data-act="probe-net">Spróbuj ponownie</button>
        <button type="button" data-act="open-downloads">Pobrane</button>`;
    el.hidden = false;
}

function setNetState(state) {
    ui.net = state;
    if (els.net) {
        els.net.hidden = state === 'online';
        els.net.textContent = netLabel();
        els.net.dataset.kind = state === 'online' ? '' : state;
    }
    renderBanner();
    scheduleProbe(state === 'online' ? NET_PROBE_MS : NET_RETRY_MS);
}

function scheduleProbe(delay) {
    clearTimeout(_probeTimer);
    // A hidden tab does not poll: the visibility listener probes on return.
    if (document.visibilityState === 'hidden') return;
    _probeTimer = setTimeout(() => { probeNet().catch(() => {}); }, delay);
}

/** Probe the NAS without `apiFetch` — a 401 must not trigger a token reload. */
async function probeNet() {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        setNetState('offline');
        return ui.net;
    }
    let reachable = false;
    try {
        const token = getToken();
        const res = await fetch('/api/system/status', {
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            cache: 'no-store',
        });
        reachable = res.status < 500;
    } catch { reachable = false; }
    setNetState(reachable ? 'online' : 'nas-down');
    if (reachable && !ui.localOnly) {
        // Server is back: pull the library and retry whatever was waiting.
        offline.resumeServerErrors();
        refreshLibrary().catch(() => {});
    }
    return ui.net;
}

/** A request failed — remember it and shorten the probe interval. */
function noteNetworkError() {
    ui.errors.push({ at: Date.now(), net: navigator.onLine === false ? 'offline' : 'nas-down' });
    if (ui.errors.length > 10) ui.errors.shift();
    if (ui.net === 'offline') return;
    if (ui.net !== 'nas-down') setNetState(navigator.onLine === false ? 'offline' : 'nas-down');
    else scheduleProbe(NET_RETRY_MS);
}

// ── theme (dark | light | auto) ────────────────────────────────────────────

function themePref() {
    try {
        const value = localStorage.getItem(THEME_KEY);
        return ['dark', 'light', 'auto'].includes(value) ? value : 'dark';
    } catch { return 'dark'; }
}

function resolvedTheme(pref = themePref()) {
    if (pref !== 'auto') return pref;
    try { return window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'; }
    catch { return 'dark'; }
}

function applyTheme(pref = themePref()) {
    const resolved = resolvedTheme(pref);
    document.documentElement.className = resolved;
    // The shared key stays light/dark so the desktop shell never sees "auto".
    try { localStorage.setItem('ethos-theme', resolved); } catch { /* private mode */ }
    const label = document.querySelector('#mu-menu [data-action="theme"]');
    if (label) {
        label.textContent = pref === 'auto' ? 'Motyw: automatyczny'
            : pref === 'light' ? 'Motyw: jasny' : 'Motyw: ciemny';
    }
}

function cycleTheme() {
    const order = ['dark', 'light', 'auto'];
    const next = order[(order.indexOf(themePref()) + 1) % order.length];
    try { localStorage.setItem(THEME_KEY, next); } catch { /* private mode */ }
    applyTheme(next);
    toast(next === 'auto' ? 'Motyw: automatyczny (system)' : next === 'light' ? 'Motyw jasny' : 'Motyw ciemny');
}

// ── playback rate (per kind, remembered on the device) ─────────────────────

function ratePrefs() {
    try {
        const raw = JSON.parse(localStorage.getItem(RATE_KEY) || '{}');
        return {
            track: Number(raw?.track) > 0 ? Number(raw.track) : 1,
            episode: Number(raw?.episode) > 0 ? Number(raw.episode) : 1.25,
        };
    } catch { return { track: 1, episode: 1.25 }; }
}

function saveRate(kind, rate) {
    const next = { ...ratePrefs(), [kind]: rate };
    try { localStorage.setItem(RATE_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

function trackKind(track) {
    return track && isEpisode(track) ? 'episode' : 'track';
}

function podcastRates() {
    try { return JSON.parse(localStorage.getItem('ethos.music.rateByPodcast') || '{}') || {}; } catch { return {}; }
}

/** Per-podcast rate override (0 = use the global episode preference). */
function podcastRate(podcastId) {
    if (!podcastId) return 0;
    const value = Number(podcastRates()[podcastId]);
    return value > 0 ? value : 0;
}

function setPodcastRate(podcastId, rate) {
    if (!podcastId) return;
    const map = podcastRates();
    map[podcastId] = Number(rate) || 1;
    try { localStorage.setItem('ethos.music.rateByPodcast', JSON.stringify(map)); } catch { /* private mode */ }
}

/** Per-podcast intro skip in seconds (0 = off, cap 300). */
function introSkip(podcastId) {
    if (!podcastId) return 0;
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.skipIntro') || '{}');
        const value = Number(map[podcastId] || 0);
        return Number.isFinite(value) && value > 0 ? Math.min(300, value) : 0;
    } catch { return 0; }
}

function setIntroSkip(podcastId, seconds) {
    if (!podcastId) return 0;
    const next = Math.max(0, Math.min(300, Math.round(Number(seconds) || 0)));
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.skipIntro') || '{}');
        if (next > 0) map[podcastId] = next;
        else delete map[podcastId];
        localStorage.setItem('ethos.music.skipIntro', JSON.stringify(map));
    } catch { /* private mode */ }
    return next;
}

/** Apply the remembered rate for the kind of track that is playing now. */
function applyRateFor(track) {
    const prefs = ratePrefs();
    const perPodcast = track && isEpisode(track) ? podcastRate(track.podcast_id || '') : 0;
    const wanted = perPodcast || prefs[trackKind(track)];
    if (wanted && Number(engine.rate) !== wanted) engine.setRate(wanted, { silent: true });
    paintRateChip();
}

function paintRateChip() {
    if (!els.rate) return;
    const rate = Number(engine.rate) || 1;
    els.rate.textContent = `${String(rate).replace('.', ',')}×`;
    els.rate.classList.toggle('active', Math.abs(rate - 1) > 0.001);
}

/** Next rate from the preset ring, persisted for the current track kind. */
function cycleRate() {
    const current = Number(engine.rate) || 1;
    const at = RATE_STEPS.findIndex((step) => Math.abs(step - current) < 0.001);
    const next = RATE_STEPS[(at + 1) % RATE_STEPS.length];
    engine.setRate(next);
    saveRate(trackKind(engine.current), next);
    paintRateChip();
    toast(next === 1 ? 'Prędkość normalna' : `Prędkość ${String(next).replace('.', ',')}×`);
}

// ── auth ───────────────────────────────────────────────────────────────────

function authed() {
    const payload = getCurrentClaims();
    if (!payload) return false;
    // A malformed token decodes to `{}`. Without the claims this app relies on
    // there is no session — render the login gate instead of the shell and wait
    // for the first 401 (QA-004).
    if (!payload.username && !payload.sub) return false;
    if (!payload.exp) return false;
    if (payload.exp * 1000 <= Date.now() + 5000) {
        try { localStorage.removeItem('token'); } catch { /* ignore */ }
        return false;
    }
    return true;
}

function showLogin(message = '') {
    els.login.hidden = false;
    els.app.hidden = true;
    els.loginError.textContent = message;
    setTimeout(() => $('mu-username')?.focus(), 60);
}

function showApp() {
    els.login.hidden = true;
    els.app.hidden = false;
}

async function login(event) {
    event.preventDefault();
    els.loginError.textContent = '';
    const username = $('mu-username').value.trim();
    const password = $('mu-password').value;
    if (!username || !password) return;
    const submit = $('mu-login-submit');
    submit.disabled = true;
    try {
        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.token) throw new Error(data.detail || 'Nie udało się zalogować');
        setToken(data.token);
        try { localStorage.setItem('token', data.token); } catch { /* ignore */ }
        $('mu-password').value = '';
        showApp();
        await startApp();
    } catch (error) {
        els.loginError.textContent = errorText(error);
    } finally {
        submit.disabled = false;
    }
}

function logout() {
    try { localStorage.removeItem('token'); } catch { /* ignore */ }
    setToken(null);
    engine.audio.pause();
    try { localStorage.removeItem('ethos.music.session'); } catch { /* ignore */ }
    showLogin();
}

// ── state ──────────────────────────────────────────────────────────────────

function applyState(state) {
    store.liked = state.liked || [];
    store.playlists = state.playlists || [];
    store.history = state.history || [];
    store.podcasts = state.podcasts || { subscribed: [], episodes: {} };
    if (!store.podcasts.episodes) store.podcasts.episodes = {};
    // The server owns "Polubione"; synthesise it only against a server that
    // predates the change (or an empty/missing response), so likes still
    // download instead of silently sitting in a list nothing mirrors.
    let likedPlaylist = store.playlists.find((playlist) => playlist.id === LIKED_PLAYLIST_ID);
    if (!likedPlaylist) {
        likedPlaylist = { id: LIKED_PLAYLIST_ID, name: LIKED_PLAYLIST_NAME, tracks: store.liked.slice() };
        store.playlists.unshift(likedPlaylist);
    }
    likedPlaylist.name = LIKED_PLAYLIST_NAME;
    likedPlaylist.tracks = likedPlaylist.tracks || [];
    if (likedPlaylist.tracks.length < store.liked.length) {
        const seen = new Set(likedPlaylist.tracks.map((track) => tkey(track)));
        store.liked.forEach((track) => {
            if (!seen.has(tkey(track))) likedPlaylist.tracks.push(track);
        });
    }
    store.loaded = true;
}

function likedPlaylist() {
    return store.playlists.find((playlist) => playlist.id === LIKED_PLAYLIST_ID) || null;
}

function updateDownloadsMenu() {
    const button = els.menu?.querySelector('[data-action="downloads"]');
    if (!button) return;
    const pending = offline.downloadsSnapshot()
        .filter((row) => ['queued', 'downloading', 'waiting'].includes(row.status)).length;
    button.textContent = pending ? `Pobrane · ${pending} w toku` : 'Pobrane';
}

/** How much of a playlist already lives on this device. */
function playlistOfflineStats(playlist, statusIndex = null) {
    const tracks = (playlist?.tracks || []).filter((track) => track && (track.id || track.file_url));
    const total = tracks.length;
    if (!total) return { total: 0, done: 0, pending: 0, percent: 0, state: 'empty', bytes: 0, bytesDone: 0 };
    // Callers with many playlists build this map once (QA-001: a full snapshot
    // per playlist made every render O(playlists × downloads)).
    const rows = statusIndex || new Map(offline.downloadsSnapshot().map((row) => [row.key, row]));
    let done = 0;
    let pending = 0;
    let bytes = 0;
    let bytesDone = 0;
    tracks.forEach((track) => {
        const row = rows.get(tkey(track));
        if (!row) return;
        const size = Number(row.bytes_total || row.bytes) || 0;
        bytes += size;
        if (row.status === 'done') { done += 1; bytesDone += Number(row.bytes) || size; }
        else if (DL_ACTIVE.has(row.status)) pending += 1;
    });
    const state = done === total ? 'full' : (done > 0 || pending > 0) ? 'partial' : 'none';
    return { total, done, pending, percent: Math.round((done / total) * 100), state, bytes, bytesDone };
}

function playlistBadgeHtml(stats) {
    if (!stats.total) return '';
    const icon = stats.state === 'full' ? '✓' : '↓';
    return `<span class="mu-card-badge ${stats.state}">${icon} ${stats.done}/${stats.total}</span>`;
}

function playlistBadgeTitle(stats) {
    if (stats.state === 'full') return `Cała playlista (${stats.total}) jest na tym urządzeniu`;
    if (stats.state === 'partial') return `${stats.done} z ${stats.total} na urządzeniu`
        + (stats.pending ? `, ${stats.pending} w kolejce` : '');
    return `Nic z ${stats.total} utworów nie jest jeszcze pobrane`;
}

/** Refresh the badges in place so a running download does not re-render the view. */
function updatePlaylistBadges() {
    const statusIndex = new Map(offline.downloadsSnapshot().map((row) => [row.key, row]));
    document.querySelectorAll('[data-playlist-badge]').forEach((el) => {
        const playlist = store.playlists.find((item) => item.id === el.dataset.playlistBadge);
        const stats = playlistOfflineStats(playlist, statusIndex);
        el.innerHTML = playlistBadgeHtml(stats);
        el.title = playlistBadgeTitle(stats);
        el.hidden = !stats.total;
    });
    const detail = document.querySelector('[data-playlist-download]');
    if (detail && ui.activePlaylist) {
        const stats = playlistOfflineStats(ui.activePlaylist, statusIndex);
        detail.textContent = stats.total
            ? `${stats.done} z ${stats.total} na urządzeniu${stats.pending ? ` · ${stats.pending} w kolejce` : ''}${stats.bytes ? ` · ${fmtBytes(stats.bytes)}` : ''}`
            : '';
        const meter = document.querySelector('[data-playlist-meter] i');
        if (meter) meter.style.width = `${stats.percent}%`;
    }
}

function setNet(offlineMode) {
    setNetState(offlineMode ? 'offline' : 'online');
}

async function loadState() {
    try {
        const state = await json('/api/music/state');
        applyState(state);
        offline.saveLibraryState(state);
        ui.lastSync = Date.now();
        setNet(false);
        syncAllPodcastDownloads();
    } catch (error) {
        noteNetworkError();
        const cached = await offline.loadLibraryState();
        if (cached) {
            applyState(cached);
            if (cached.saved_at) ui.lastSync = Number(cached.saved_at) || ui.lastSync;
            logWarn('Music state from cache', errorText(error));
        } else {
            ui.net = navigator.onLine === false ? 'offline' : 'nas-down';
            logWarn('Music state unavailable', errorText(error));
        }
    }
    try {
        const radio = await json('/api/music/radio/state');
        store.radioFavorites = radio.favorites || [];
        store.radioRecents = radio.recents || [];
    } catch { /* radio state is optional offline */ }
    try {
        const shared = await json('/api/sharing/incoming?kind=playlist');
        store.sharedPlaylists = shared.grants || [];
    } catch { store.sharedPlaylists = []; }
    offline.syncPlaylists(store.playlists);
    updateDownloadsMenu();
}

let _lastRefresh = 0;

/** Quiet refresh for a PWA that was left in the background.
 *
 * Playlists edited on the desktop (or likes added there) must reach the phone
 * without a full reload — that is what starts the offline mirror. Throttled so
 * switching tabs does not hammer the NAS.
 */
async function refreshLibrary({ force = false } = {}) {
    if (!getToken()) return;
    if (!force && Date.now() - _lastRefresh < 15000) return;
    _lastRefresh = Date.now();
    try {
        const state = await json('/api/music/state');
        applyState(state);
        offline.saveLibraryState(state);
        ui.lastSync = Date.now();
        syncAllPodcastDownloads();
        await persistPlaylists();
        updateDownloadsMenu();
        if (['home', 'library', 'playlist'].includes(ui.view)) renderView();
        if (engine.current) updatePlayer();
    } catch (error) { /* offline — keep the cached library */
        noteNetworkError();
        logWarn('Music library refresh failed', errorText(error));
    }
}

async function persistPlaylists() {
    offline.syncPlaylists(store.playlists);
}

// ── app start ──────────────────────────────────────────────────────────────

async function startApp({ offlineOnly = false } = {}) {
    showApp();
    applyTheme();
    setNetState(navigator.onLine === false ? 'offline' : 'online');
    await offline.initOffline((payload) => {
        updateDownloadsMenu();
        updatePlaylistBadges();
        const visible = ui.view === 'downloads' || ui.view === 'settings';
        if (payload?.reason === 'progress') { if (visible) patchDownloads(); return; }
        if (payload?.reason === 'storage') { if (visible) { patchStorageUi(); patchDownloadBar(); } return; }
        if (visible) renderView();
    });
    // Wire before the first paint: the optimistic screen below must be tappable.
    engine.restoreSession();
    wireEngine();
    wirePublicUi();
    if (!offlineOnly) {
        // Paint from the IndexedDB snapshot first — the three NAS round-trips in
        // loadState() must not leave the user looking at an empty sidebar.
        const cached = await offline.loadLibraryState().catch(() => null);
        if (cached) {
            applyState(cached);
            ui.lastSync = Number(cached.saved_at) || null;
            if (!ui.view || ui.view === 'home') renderView();
            updateMini();
        }
        await loadState();
        loadDeviceState().catch(() => {});
        reportDeviceCount().catch(() => {});
        probeNet().catch(() => {});
    }
    if (offlineOnly) {
        // A plane can outlast the JWT: play what is already on the device and
        // keep every server-backed view out of reach.
        ui.localOnly = true;
        setNetState('offline');
        if (els.net) { els.net.textContent = 'Offline — pobrane utwory'; }
        ui.view = 'downloads';
        renderView();
        updateMini();
        updatePlayer();
        return;
    }
    const params = new URLSearchParams(location.search);
    const sharedUrl = params.get('url') || '';
    if (sharedUrl || params.get('text') || params.get('title')) {
        // Web Share Target: the OS handed us a link (YouTube, podcast, audio URL).
        handleSharedLink({ url: sharedUrl, text: params.get('text') || '', title: params.get('title') || '' });
        try { history.replaceState({ musicView: 'home' }, '', '/music'); } catch { /* ignore */ }
    }
    const initial = params.get('view');
    const detailId = params.get('id') || '';
    if (initial === 'playlist' && detailId) {
        ui.view = 'home';
        renderView();
        openPlaylistById(detailId, { push: false });
    } else if (initial === 'podcast' && detailId) {
        ui.view = 'home';
        renderView();
        openPodcast(detailId, { push: false });
    } else {
        ui.view = ['search', 'downloads', 'library', 'radio', 'podcasts', 'settings', 'maintenance', 'diagnostics'].includes(initial) ? initial : 'home';
        renderView();
    }
    updateMini();
    updatePlayer();
}

// ── routing ────────────────────────────────────────────────────────────────

function navView(view) {
    if (view === 'playlist' || view === 'podcast') return view === 'playlist' ? 'library' : 'podcasts';
    return view;
}

function setNavActive(view) {
    const active = navView(view);
    els.nav.querySelectorAll('.mu-navitem').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.view === active);
    });
}

function go(view) {
    ui.view = view;
    if (view !== 'playlist') ui.activePlaylist = null;
    if (view !== 'podcast') ui.activePodcast = null;
    setNavActive(view);
    renderView();
    els.content.scrollTop = 0;
}

function renderView() {
    setNavActive(ui.view);
    switch (ui.view) {
        case 'search': renderSearch(); break;
        case 'podcasts': renderPodcasts(); break;
        case 'radio': renderRadio(); break;
        case 'library': renderLibrary(); break;
        case 'downloads': renderDownloads(); break;
        case 'settings': renderSettings(); break;
        case 'maintenance': renderMaintenance(); break;
        case 'diagnostics': renderDiagnostics(); break;
        case 'playlist': renderPlaylistDetail(); break;
        case 'podcast': renderPodcastDetail(); break;
        default: renderHome();
    }
    updatePlaylistBadges();
    updateDownloadsMenu();
    hydrateCovers();
}

function loadingHtml(text = 'Ładowanie…', rows = 4) {
    const skeleton = Array.from({ length: rows }, () => `
        <div class="mu-skeleton-row" aria-hidden="true">
            <span class="mu-skeleton art"></span>
            <span class="mu-skeleton-main">
                <span class="mu-skeleton line title"></span>
                <span class="mu-skeleton line sub"></span>
            </span>
        </div>`).join('');
    return `<div role="status" aria-label="${esc(text)}">${skeleton}</div>`;
}

function emptyHtml(text, actions = null) {
    if (!actions || !actions.length) return `<p class="mu-empty">${esc(text)}</p>`;
    const buttons = actions.map((action) => `<button type="button" class="mu-btn small" data-act="${esc(action.act)}"${action.arg ? ` data-arg="${esc(action.arg)}"` : ''}>${esc(action.label)}</button>`).join(' ');
    return `<div class="mu-empty"><div>${esc(text)}</div><div class="mu-empty-cta">${buttons}</div></div>`;
}

/** Failure state with a retry action (never a bare "HTTP 500"). */
function errorHtml(message, act = 'retry-view') {
    return `<div class="mu-error" role="alert">
        <div>${esc(message)}</div>
        <button type="button" class="mu-btn small" data-act="${esc(act)}">Spróbuj ponownie</button>
    </div>`;
}

// ── shared markup ──────────────────────────────────────────────────────────

function rowHtml(track, { sub = '', badge = '', ctx = 'search', duration = true } = {}) {
    const key = tkey(track);
    const art = artUrl(track);
    const local = offline.hasLocal(track);
    const dur = trackDuration(track);
    const badgeCls = badge?.cls ? ` ${badge.cls}` : '';
    return `
    <div class="mu-swipe" data-swipe-key="${esc(key)}" data-swipe-ctx="${esc(ctx)}">
    ${swipeActionsHtml(track, ctx)}
    <div class="mu-row idle-hidden" data-act="play-track" data-key="${esc(key)}" data-ctx="${esc(ctx)}" role="button" tabindex="0">
        ${art ? `<img class="mu-row-art" src="${esc(art)}" data-cover-key="${esc(key)}" alt="" loading="lazy" decoding="async">`
        : '<span class="mu-row-art" aria-hidden="true"></span>'}
        <div class="mu-row-main">
            <div class="mu-row-title">${esc(track.title || track.name || '')}</div>
            <div class="mu-row-sub">${esc(sub || track.artist || '')}</div>
        </div>
        ${local ? '<span class="mu-row-badge">offline</span>' : ''}
        ${badge ? `<span class="mu-row-badge${badgeCls}">${esc(badge.text)}</span>` : ''}
        ${duration && dur ? `<span class="mu-row-dur">${fmtDur(dur)}</span>` : ''}
        <button type="button" class="mu-row-more" data-act="track-menu" data-key="${esc(key)}" data-ctx="${esc(ctx)}" aria-label="Opcje utworu">⋮</button>
    </div>
    </div>`;
}

/**
 * Buttons revealed under a row: like + queue always, plus one that fits the list.
 */
function swipeActionsHtml(track, ctx = 'search') {
    const key = tkey(track);
    const liked = store.liked.some((item) => tkey(item) === key);
    const buttons = [
        `<button type="button" class="mu-swipe-act${liked ? ' on' : ''}" data-act="swipe-like" data-key="${esc(key)}" aria-label="Polub" aria-pressed="${liked}">${liked ? '♥' : '♡'}</button>`,
        `<button type="button" class="mu-swipe-act" data-act="swipe-queue" data-key="${esc(key)}" aria-label="Do kolejki">＋</button>`,
    ];
    if (ctx === 'playlist') {
        buttons.push(`<button type="button" class="mu-swipe-act danger" data-act="swipe-remove" data-key="${esc(key)}" aria-label="Usuń z playlisty">✕</button>`);
    } else if (ctx === 'server') {
        buttons.push(`<button type="button" class="mu-swipe-act" data-act="swipe-device" data-key="${esc(key)}" aria-label="Pobierz na telefon">↓</button>`);
    } else if (isEpisode(track)) {
        buttons.push(`<button type="button" class="mu-swipe-act" data-act="swipe-played" data-key="${esc(key)}" aria-label="Oznacz jako przesłuchane">✓</button>`);
    }
    return `<div class="mu-swipe-actions">${buttons.join('')}</div>`;
}

function cardHtml({ image, label, sub, act, id, playlistId = '', coverKey = '' }) {
    return `
    <div class="mu-card" data-act="${esc(act)}" data-id="${esc(id || '')}" role="button" tabindex="0">
        ${image ? `<img class="mu-card-cover" src="${esc(image)}" ${coverKey ? `data-cover-key="${esc(coverKey)}"` : ''} alt="" loading="lazy" decoding="async">`
        : '<span class="mu-card-cover" aria-hidden="true"></span>'}
        <div class="mu-card-label">${esc(label || '')}</div>
        <div class="mu-card-sub">${esc(sub || '')}</div>
        ${playlistId ? `<span class="mu-card-status" data-playlist-badge="${esc(playlistId)}" hidden></span>` : ''}
    </div>`;
}

// ── home ───────────────────────────────────────────────────────────────────

function renderHome() {
    const recent = store.history.slice(0, 8);
    indexTracks(recent);
    setQueueContext(recent);
    const playlistCards = store.playlists.slice(0, 6).map((playlist) => cardHtml({
        image: artUrl(playlist.tracks?.[0] || {}),
        label: playlist.name,
        sub: `${playlist.tracks?.length || 0} utworów`,
        act: 'open-playlist',
        id: playlist.id,
        playlistId: playlist.id,
        coverKey: playlist.tracks?.[0] ? tkey(playlist.tracks[0]) : '',
    })).join('');

    els.content.innerHTML = `
        <h1 class="mu-h1">${esc(nowGreeting())}</h1>
        <div class="mu-grid">
            <div class="mu-tile tile-radio" data-act="go" data-view="radio" role="button" tabindex="0">Radio</div>
            <div class="mu-tile tile-podcasts" data-act="go" data-view="podcasts" role="button" tabindex="0">Podcasty</div>
            <div class="mu-tile tile-downloads" data-act="go" data-view="downloads" role="button" tabindex="0">Pobrane</div>
            <div class="mu-tile tile-library" data-act="go" data-view="library" role="button" tabindex="0">Biblioteka</div>
        </div>
        ${recent.length ? `<h2 class="mu-section-title">Ostatnio odtwarzane</h2>${recent.map((track) => rowHtml(track, { ctx: 'home' })).join('')}` : ''}
        ${playlistCards ? `<h2 class="mu-section-title">Twoje playlisty</h2><div class="mu-grid">${playlistCards}</div>` : ''}
        ${!recent.length && !playlistCards ? emptyHtml('Zacznij od wyszukania utworu — wszystko, co dodasz do playlisty, pobierze się na telefon.') : ''}
    `;
}

// ── search ─────────────────────────────────────────────────────────────────

function emptySearchState(query) {
    return {
        query: query || '',
        tracks: [],
        tracksTotal: 0,
        hasMore: false,
        nextOffset: 0,
        podcasts: [],
        radio: [],
        library: [],
        playlists: [],
    };
}

function paintSearchIntro() {
    const results = $('mu-results');
    if (!results) return;
    const history = searchHistory();
    const local = offline.stats();
    const localLine = local.count
        ? `<p class="mu-muted">Na tym urządzeniu: ${local.count} utworów · ${fmtBytes(local.bytes)} — wpisz frazę, żeby szukać także bez sieci.</p>`
        : '';
    results.innerHTML = `${localLine}${history.length
        ? `<h2 class="mu-section-title">Ostatnie wyszukiwania</h2>${history.map((q) => `
            <div class="mu-row" data-act="history" data-query="${esc(q)}" role="button" tabindex="0">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main"><div class="mu-row-title">${esc(q)}</div></div>
            </div>`).join('')}`
        : emptyHtml('Wpisz tytuł, wykonawcę, podcast albo stację radiową.')}`;
}

const SEARCH_FILTERS = [
    { id: 'all', label: 'Wszystko' },
    { id: 'tracks', label: 'Utwory' },
    { id: 'podcasts', label: 'Podcasty' },
    { id: 'radio', label: 'Radio' },
    { id: 'library', label: 'Biblioteka NAS' },
    { id: 'playlists', label: 'Playlisty' },
];

function searchFilterChips() {
    return `<div class="mu-chips" role="tablist" aria-label="Filtr wyników">${SEARCH_FILTERS.map((filter) => `
        <button type="button" class="mu-chip${ui.searchFilter === filter.id ? ' active' : ''}"
                data-act="search-filter" data-filter="${filter.id}"
                role="tab" aria-selected="${ui.searchFilter === filter.id}">${filter.label}</button>`).join('')}</div>`;
}

/** Render the accumulated search state — appending a page only extends it. */
function paintSearchResults() {
    const state = ui.searchState;
    const results = $('mu-results');
    if (!state || !results) return;
    const suggest = $('mu-suggest');
    if (suggest) suggest.hidden = true;
    const filter = ui.searchFilter;
    const show = (kind) => filter === 'all' || filter === kind;
    // The device is always searched: it works offline and adds the copies the
    // NAS search does not know about (e.g. a playlist downloaded on the train).
    const local = offline.searchLocal(state.query, { limit: 20 })
        .filter((track) => !state.tracks.some((item) => tkey(item) === tkey(track)));
    indexTracks(local);
    const empty = !local.length && !state.tracks.length && !state.podcasts.length && !state.radio.length
        && !state.library.length && !state.playlists.length;
    const stats = offline.stats();
    const offlineHint = ui.net === 'online' || !stats.count ? ''
        : `<p class="mu-muted">Szukasz też w ${stats.count} utworach na telefonie.</p>`;
    results.innerHTML = `
        ${searchFilterChips()}
        ${offlineHint}
        ${local.length && show('tracks')
            ? `<h2 class="mu-section-title">Na tym urządzeniu</h2>${local.map((track) => rowHtml(track, { ctx: 'local' })).join('')}` : ''}
        ${state.tracks.length && show('tracks') ? `<h2 class="mu-section-title">Utwory</h2>${state.tracks.map((track) => rowHtml(track, { ctx: 'search' })).join('')}` : ''}
        ${state.hasMore && show('tracks') ? `<button type="button" class="mu-more" data-act="more-tracks" data-offset="${state.nextOffset}">Więcej wyników</button>` : ''}
        ${state.podcasts.length && show('podcasts') ? `<h2 class="mu-section-title">Podcasty</h2><div class="mu-grid">${state.podcasts.slice(0, 6).map((podcast) => cardHtml({
        image: podcast.cover_url || podcast.image,
        label: podcast.name,
        sub: podcast.author || '',
        act: 'open-podcast',
        id: podcast.id,
    })).join('')}</div>` : ''}
        ${state.radio.length && show('radio') ? `<h2 class="mu-section-title">Stacje radiowe</h2>${state.radio.slice(0, 8).map((station) => stationRowHtml(station)).join('')}` : ''}
        ${state.library.length && show('library') ? `<h2 class="mu-section-title">Biblioteka NAS</h2>${state.library.map((track) => rowHtml(track, { ctx: 'library' })).join('')}` : ''}
        ${state.playlists.length && show('playlists') ? `<h2 class="mu-section-title">Playlisty</h2>${state.playlists.map((playlist) => `
            <div class="mu-row" data-act="open-playlist" data-id="${esc(playlist.id || '')}" role="button" tabindex="0">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(playlist.name || '')}</div>
                    <div class="mu-row-sub">${esc(String(playlist.tracks_count || 0))} utworów</div>
                </div>
            </div>`).join('')}` : ''}
        ${empty ? emptyHtml(ui.net === 'online'
            ? 'Brak wyników.'
            : `Brak wyników. Bez sieci szukam tylko w ${stats.count} pobranych utworach.`) : ''}
    `;
    setQueueContext(local.length && ui.net !== 'online' ? local : state.tracks);
    hydrateCovers(results);
}

function renderSearch() {
    const state = ui.searchState;
    els.content.innerHTML = `
        <input class="mu-searchfield" id="mu-search-input" type="search" placeholder="Czego chcesz posłuchać?"
               autocomplete="off" aria-label="Szukaj muzyki" value="${esc(state?.query || '')}">
        <div class="mu-chips" id="mu-search-chips">
            ${CATEGORIES.map((category, index) => `<button type="button" class="mu-chip" data-act="category" data-index="${index}">${esc(category.name)}</button>`).join('')}
        </div>
        <div class="mu-suggest" id="mu-suggest" hidden></div>
        <div id="mu-results"></div>
    `;
    if (state) paintSearchResults();
    else paintSearchIntro();
    const input = $('mu-search-input');
    if (!input) return;
    let suggestTimer = null;
    let searchTimer = null;
    input.addEventListener('input', () => {
        const value = input.value.trim();
        clearTimeout(suggestTimer);
        clearTimeout(searchTimer);
        if (value.length < 2) {
            const suggest = $('mu-suggest');
            if (suggest) suggest.hidden = true;
            return;
        }
        suggestTimer = setTimeout(() => loadSuggestions(value), 140);
        // Android searches while you type; Enter still submits immediately.
        searchTimer = setTimeout(() => runSearch(value, { record: false }), 350);
    });
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            clearTimeout(searchTimer);
            const value = input.value.trim();
            if (value) runSearch(value);
        }
    });
    input.focus({ preventScroll: true });
}

async function loadSuggestions(query) {
    const seq = ++ui.suggestSeq;
    try {
        const data = await json(`/api/music/search/suggest?q=${encodeURIComponent(query)}&limit=8`);
        if (seq !== ui.suggestSeq) return;
        const items = data.items || [];
        const box = $('mu-suggest');
        if (!box) return;
        if (!items.length) { box.hidden = true; return; }
        box.innerHTML = items.map((item) => `
            <div class="mu-suggest-item" data-act="suggest" data-type="${esc(item.type)}"
                 data-id="${esc(item.id || '')}" data-title="${esc(item.title || '')}"
                 data-sub="${esc(item.subtitle || '')}" data-image="${esc(item.image || '')}">
                <span class="mu-suggest-kind">${esc(item.type)}</span>
                ${item.image ? `<img class="mu-suggest-thumb" src="${esc(item.image)}" alt="" loading="lazy">` : ''}
                <span class="mu-suggest-main">
                    <span class="mu-suggest-title">${esc(item.title || '')}</span>
                    <span class="mu-suggest-sub">${esc(item.subtitle || '')}</span>
                </span>
            </div>`).join('');
        box.hidden = false;
    } catch (error) {
        logWarn('Music suggestions failed', errorText(error));
    }
}

async function runSearch(query, { append = false, record = true } = {}) {
    const q = String(query || '').trim();
    if (!q) return;
    const seq = ++ui.searchSeq;
    if (!append) {
        ui.searchState = emptySearchState(q);
        ui.searchStations = [];
        if (record) pushSearchHistory(q);
        const box = $('mu-results');
        if (box) box.innerHTML = loadingHtml();
    }
    const state = ui.searchState;
    if (!state) return;
    const offset = append ? state.nextOffset : 0;
    try {
        const data = await json(`/api/music/search?type=all&q=${encodeURIComponent(q)}&limit=20&offset=${offset}`);
        if (seq !== ui.searchSeq || ui.searchState !== state) return;
        const page = data.tracks?.items || [];
        const seen = new Set(state.tracks.map((track) => tkey(track)));
        page.forEach((track) => {
            if (!track || seen.has(tkey(track))) return;
            seen.add(tkey(track));
            state.tracks.push(track);
        });
        state.tracksTotal = Number(data.tracks?.total) || state.tracks.length;
        state.hasMore = !!data.tracks?.has_more;
        state.nextOffset = offset + page.length;
        if (!append) {
            state.podcasts = data.podcasts?.items || [];
            state.radio = data.radio?.items || [];
            state.library = data.library?.items || [];
            state.playlists = data.playlists?.items || [];
            ui.searchStations = state.radio;
        }
        indexTracks(state.tracks);
        indexTracks(state.library);
        paintSearchResults();
    } catch (error) {
        if (seq !== ui.searchSeq) return;
        if (append) {
            toast(`Nie udało się wczytać kolejnych wyników: ${errorText(error)}`, 'warning');
            return;
        }
        noteNetworkError();
        const box = $('mu-results');
        const stats = offline.stats();
        if (box) {
            box.innerHTML = stats.count
                ? `${errorHtml(`Wyszukiwanie w NAS nie powiodło się: ${errorText(error)}`)}
                   <h2 class="mu-section-title">Na tym urządzeniu</h2>
                   ${offline.searchLocal(q, { limit: 20 }).map((track) => rowHtml(track, { ctx: 'local' })).join('')
                     || emptyHtml('Brak pobranych utworów pasujących do tej frazy.')}`
                : errorHtml(`Wyszukiwanie nie powiodło się: ${errorText(error)}`);
            hydrateCovers(box);
        }
        logError('Music search failed', `${q}: ${errorText(error)}`);
    }
}

// ── podcasts ───────────────────────────────────────────────────────────────

async function ensurePodcastCatalog() {
    if (ui.podcastCatalog) return ui.podcastCatalog;
    const data = await json('/api/music/podcasts/catalog?limit=80&sort=popular');
    ui.podcastCatalog = data;
    return data;
}

async function renderPodcasts() {
    if (ui.net !== 'online') { renderPodcastsOffline(); return; }
    const subscribed = store.podcasts.subscribed || [];
    els.content.innerHTML = `
        ${subscribed.length ? `<h2 class="mu-section-title">Twoje podcasty</h2>
            <div class="mu-grid">${subscribed.map((pod) => cardHtml({
        image: pod.cover, label: pod.title, sub: 'Subskrybowane', act: 'open-podcast', id: pod.id,
    })).join('')}</div>` : ''}
        <h2 class="mu-section-title">Katalog</h2>
        <input class="mu-searchfield" id="mu-podcast-filter" type="search" placeholder="Filtruj podcasty…" aria-label="Filtruj podcasty">
        <div class="mu-chips" id="mu-podcast-chips"></div>
        <div id="mu-podcast-catalog">${loadingHtml()}</div>
        <button type="button" class="mu-more" data-act="add-feed">Dodaj własny kanał RSS</button>
    `;
    try {
        const catalog = await ensurePodcastCatalog();
        const box = $('mu-podcast-catalog');
        if (!box) return;
        const items = catalog.items || [];
        const categories = catalog.categories || [];
        const chips = $('mu-podcast-chips');
        if (chips) {
            chips.innerHTML = `<button type="button" class="mu-chip active" data-podcast-cat="">Wszystkie</button>`
                + categories.map((category) => `<button type="button" class="mu-chip" data-podcast-cat="${esc(category)}">${esc(category)}</button>`).join('');
        }
        let filter = '';
        let category = '';
        const paint = () => {
            const needle = filter.toLowerCase();
            const visible = items.filter((item) => {
                const matchesQuery = !needle || `${item.name} ${item.author}`.toLowerCase().includes(needle);
                const matchesCategory = !category || item.category === category;
                return matchesQuery && matchesCategory;
            });
            box.innerHTML = visible.length ? `<div class="mu-grid">${visible.map((pod) => cardHtml({
                image: pod.cover_url, label: pod.name, sub: `${pod.author || ''}${pod.episode_count ? ` · ${pod.episode_count} odc.` : ''}`,
                act: 'open-podcast', id: pod.id,
            })).join('')}</div>` : emptyHtml('Brak podcastów w tym filtrze.');
        };
        paint();
        const input = $('mu-podcast-filter');
        if (input) input.addEventListener('input', () => { filter = input.value.trim(); paint(); });
        if (chips) {
            chips.addEventListener('click', (event) => {
                const button = event.target.closest('[data-podcast-cat]');
                if (!button) return;
                category = button.dataset.podcastCat || '';
                chips.querySelectorAll('.mu-chip').forEach((chip) => chip.classList.toggle('active', chip === button));
                paint();
            });
        }
    } catch (error) {
        const box = $('mu-podcast-catalog');
        noteNetworkError();
        if (box) box.innerHTML = errorHtml(`Katalog niedostępny: ${errorText(error)}`);
        logError('Podcast catalog failed', errorText(error));
    }
}

/** Offline: only the episodes that were downloaded are playable. */
function renderPodcastsOffline() {
    const rows = offline.downloadsSnapshot()
        .filter((row) => row.kind === 'episode' && row.status === 'done' && row.track);
    const tracks = rows.map((row) => ({ ...row.track, local: true }));
    indexTracks(tracks);
    setQueueContext(tracks);
    els.content.innerHTML = `
        <h1 class="mu-h1">Podcasty</h1>
        <p class="mu-muted">Bez sieci dostępne są tylko pobrane odcinki. Katalog i odświeżanie feedów wymagają połączenia z NAS.</p>
        ${tracks.length
            ? tracks.map((track) => rowHtml(track, { ctx: 'episode-local', sub: track.artist || '' })).join('')
            : emptyHtml('Brak pobranych odcinków.', [{ label: 'Spróbuj ponownie', act: 'probe-net' }])}
    `;
    hydrateCovers(els.content);
}

function podcastFromCatalog(id) {
    const items = ui.podcastCatalog?.items || [];
    return items.find((item) => item.id === id) || null;
}

async function openPodcast(id, { push = true } = {}) {
    const subscribed = (store.podcasts.subscribed || []).find((pod) => pod.id === id);
    const item = podcastFromCatalog(id);
    const catalog = subscribed || (item ? {
        id: item.id,
        title: item.name,
        desc: item.description || '',
        rss_url: item.rss_url,
        cover: item.cover_url || '',
    } : null);
    if (!catalog) { toast('Nie znaleziono podcastu', 'error'); return; }
    ui.activePodcast = catalog;
    ui.view = 'podcast';
    setNavActive('podcast');
    if (push) { try { history.pushState({ musicView: 'podcast', id }, ''); } catch { /* ignore */ } }
    renderPodcastDetail();
    els.content.scrollTop = 0;
}

async function renderPodcastDetail() {
    const pod = ui.activePodcast;
    if (!pod) { go('podcasts'); return; }
    const subscribed = (store.podcasts.subscribed || []).find((item) => item.id === pod.id);
    const episodes = (subscribed && store.podcasts.episodes?.[subscribed.id]) || [];
    indexTracks(episodes);
    setQueueContext(episodes);
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Wstecz">←</button>
        <div class="mu-detail-head">
            ${pod.cover ? `<img class="mu-detail-cover" src="${esc(pod.cover)}" alt="" loading="lazy">` : ''}
            <div>
                <div class="mu-detail-label">Podcast</div>
                <div class="mu-detail-title">${esc(pod.title || 'Podcast')}</div>
                <div class="mu-detail-meta">${esc(pod.desc || '')}</div>
            </div>
        </div>
        <div class="mu-detail-actions">
            <button type="button" class="mu-smcircle" data-act="podcast-refresh" data-id="${esc(pod.id)}">Odśwież odcinki</button>
            ${subscribed ? `<button type="button" class="mu-smcircle" data-act="podcast-auto" data-id="${esc(subscribed.id)}" aria-pressed="${isPodcastAuto(subscribed.id)}">${isPodcastAuto(subscribed.id) ? '✓ Pobieraj nowe odcinki' : 'Pobieraj nowe odcinki'}</button>` : ''}
            ${subscribed ? `<button type="button" class="mu-smcircle" data-act="podcast-rate" data-id="${esc(subscribed.id)}">Prędkość ${String(podcastRate(subscribed.id) || ratePrefs().episode).replace('.', ',')}×</button>` : ''}
            ${subscribed ? `<button type="button" class="mu-smcircle" data-act="podcast-intro" data-id="${esc(subscribed.id)}">Pomiń intro${introSkip(subscribed.id) ? ` (${introSkip(subscribed.id)} s)` : ''}</button>` : ''}
            ${subscribed ? `<button type="button" class="mu-smcircle" data-act="podcast-keep" data-id="${esc(subscribed.id)}">Odcinki: ${keepPlayed(subscribed.id) ? `ostatnie ${keepPlayed(subscribed.id)}` : 'wszystkie'}</button>` : ''}
            ${subscribed ? `<button type="button" class="mu-smcircle" data-act="podcast-unsubscribe" data-id="${esc(subscribed.id)}">Odsubskrybuj</button>` : ''}
        </div>
        ${episodes.length ? episodes.map((episode) => rowHtml(episode, {
        ctx: 'episode', sub: episode.artist || '', duration: true,
    })).join('') : ui.podcastFailedId === pod.id
        ? emptyHtml('Nie udało się pobrać odcinków. Użyj „Odśwież odcinki”.')
        : `<div class="mu-spin" role="status" aria-label="Ładowanie odcinków"></div>`}
    `;
    if (!episodes.length && ui.podcastFailedId !== pod.id) await refreshPodcast(pod, subscribed);
    decorateEpisodeRows(els.content).catch(() => {});
}

async function refreshPodcast(pod, subscribed) {
    try {
        if (!subscribed) {
            await apiPost('/api/music/podcasts/subscribe', { podcast: pod });
            const state = await json('/api/music/state');
            applyState(state);
            offline.saveLibraryState(state);
        }
        const sub = (store.podcasts.subscribed || []).find((item) => item.rss_url === pod.rss_url);
        if (!sub) throw new Error('Subskrypcja nie została zapisana');
        const feed = await json(`/api/music/podcast-feed?url=${encodeURIComponent(sub.rss_url)}&limit=25`);
        const episodes = (feed.episodes || []).map((episode) => ({
            id: episode.id,
            title: episode.title,
            artist: episode.artist || '',
            thumbnail: episode.thumb || '',
            duration: Number(episode.dur) || 0,
            file_url: episode.file_url,
            chapters_url: episode.chapters_url || '',
            date: episode.date,
            is_episode: true,
            podcast_id: sub.id,
        }));
        store.podcasts.episodes = store.podcasts.episodes || {};
        store.podcasts.episodes[sub.id] = episodes;
        await json(`/api/music/podcasts/${sub.id}/episodes`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ episodes }),
        }).catch(() => {});
        ui.activePodcast = sub;
        ui.podcastFailedId = null;
        syncPodcastDownloads(sub.id, episodes);
        renderPodcastDetail();
    } catch (error) {
        toast(`Nie udało się pobrać odcinków: ${errorText(error)}`, 'error');
        logError('Podcast feed failed', errorText(error));
        ui.podcastFailedId = pod.id;
        renderPodcastDetail();
    }
}

async function addCustomFeed() {
    const url = await promptText('Kanał RSS', 'https://…/feed.xml');
    if (!url) return;
    try {
        const feed = await json(`/api/music/podcast-feed?url=${encodeURIComponent(url)}&limit=25`);
        const pod = {
            id: await sha16(url),
            title: feed.title || 'Podcast',
            desc: feed.description || '',
            rss_url: url,
            cover: feed.cover_url || '',
        };
        await apiPost('/api/music/podcasts/subscribe', { podcast: pod });
        const state = await json('/api/music/state');
        applyState(state);
        offline.saveLibraryState(state);
        ui.podcastCatalog = null;
        const sub = (store.podcasts.subscribed || []).find((item) => item.rss_url === url) || pod;
        ui.activePodcast = sub;
        ui.view = 'podcast';
        await refreshPodcast(sub, sub);
    } catch (error) {
        toast(`Nie udało się dodać kanału: ${errorText(error)}`, 'error');
        logError('Custom feed failed', errorText(error));
    }
}

// ── radio ──────────────────────────────────────────────────────────────────

async function ensureStations() {
    if (ui.stations) return ui.stations;
    const data = await json('/api/music/radio/stations');
    ui.stations = data.stations || [];
    ui.stationCategories = data.categories || [];
    return ui.stations;
}

function stationRowHtml(station, { favourite = store.radioFavorites.includes(station.id) } = {}) {
    return `
    <div class="mu-row idle-hidden" data-act="play-station" data-station="${esc(station.id)}" role="button" tabindex="0">
        ${station.logo ? `<img class="mu-row-art logo" src="${esc(station.logo)}" alt="" loading="lazy">`
        : '<span class="mu-row-art" aria-hidden="true"></span>'}
        <div class="mu-row-main">
            <div class="mu-row-title">${esc(station.name)}</div>
            <div class="mu-row-sub">${esc([station.city, station.category].filter(Boolean).join(' · '))}</div>
        </div>
        <button type="button" class="mu-row-more" data-act="station-fav" data-station="${esc(station.id)}"
                aria-label="Ulubione">${favourite ? '★' : '☆'}</button>
    </div>`;
}

async function renderRadio() {
    if (ui.net !== 'online') { renderRadioOffline(); return; }
    els.content.innerHTML = `
        <h1 class="mu-h1">Radio</h1>
        <input class="mu-searchfield" id="mu-radio-filter" type="search" placeholder="Szukaj stacji…" aria-label="Szukaj stacji">
        <div class="mu-chips" id="mu-radio-chips"></div>
        <div id="mu-radio-recent"></div>
        <div id="mu-radio-fav"></div>
        <div id="mu-radio-list">${loadingHtml()}</div>
    `;
    try {
        const stations = await ensureStations();
        const box = $('mu-radio-list');
        const chips = $('mu-radio-chips');
        if (!box) return;
        let filter = '';
        let category = '';
        if (chips) {
            chips.innerHTML = '<button type="button" class="mu-chip active" data-radio-cat="">Wszystkie</button>'
                + ui.stationCategories.map((name) => `<button type="button" class="mu-chip" data-radio-cat="${esc(name)}">${esc(name)}</button>`).join('');
            chips.addEventListener('click', (event) => {
                const button = event.target.closest('[data-radio-cat]');
                if (!button) return;
                category = button.dataset.radioCat || '';
                chips.querySelectorAll('.mu-chip').forEach((chip) => chip.classList.toggle('active', chip === button));
                paint();
            });
        }
        const paint = () => {
            const needle = filter.toLowerCase();
            const visible = stations.filter((station) => {
                const text = `${station.name} ${station.city} ${station.tags}`.toLowerCase();
                return (!needle || text.includes(needle)) && (!category || station.category === category);
            });
            box.innerHTML = visible.length ? visible.map((station) => stationRowHtml(station, {
                favourite: store.radioFavorites.includes(station.id),
            })).join('') : emptyHtml('Brak stacji w tym filtrze.');
        };
        paint();
        const input = $('mu-radio-filter');
        if (input) input.addEventListener('input', () => { filter = input.value.trim(); paint(); });
        paintRadioRecents();
        paintFavourites();
    } catch (error) {
        const box = $('mu-radio-list');
        noteNetworkError();
        if (box) box.innerHTML = errorHtml(`Katalog stacji niedostępny: ${errorText(error)}`);
        logError('Radio catalog failed', errorText(error));
    }
}

/** Radio is live: without the NAS there is nothing to play, only favourites. */
function renderRadioOffline() {
    const favourites = (ui.stations || []).filter((station) => store.radioFavorites.includes(station.id));
    els.content.innerHTML = `
        <h1 class="mu-h1">Radio</h1>
        <div class="mu-error" role="status">
            <div>Radio gra na żywo, więc potrzebuje połączenia z NAS. Wróć do sieci, żeby słuchać stacji.</div>
            <button type="button" class="mu-btn small" data-act="probe-net">Spróbuj ponownie</button>
        </div>
        ${favourites.length ? `<h2 class="mu-section-title">Ulubione</h2>${favourites.map((station) => `
            <div class="mu-row">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(station.name || '')}</div>
                    <div class="mu-row-sub">wymaga sieci</div>
                </div>
            </div>`).join('')}` : ''}
    `;
}

function paintFavourites() {
    const box = $('mu-radio-fav');
    if (!box || !ui.stations) return;
    const favourites = ui.stations.filter((station) => store.radioFavorites.includes(station.id));
    if (!favourites.length) { box.innerHTML = ''; return; }
    box.innerHTML = `<h2 class="mu-section-title">Ulubione</h2>${favourites.map((station) => stationRowHtml(station, { favourite: true })).join('')}`;
}

function paintRadioRecents() {
    const box = $('mu-radio-recent');
    if (!box || !ui.stations) return;
    const recent = store.radioRecents
        .map((id) => ui.stations.find((station) => station.id === id))
        .filter(Boolean)
        .slice(0, 5);
    box.innerHTML = recent.length
        ? `<h2 class="mu-section-title">Ostatnio słuchane</h2>${recent.map((station) => stationRowHtml(station)).join('')}`
        : '';
}

function stationById(id) {
    return (ui.stations || []).find((station) => station.id === id)
        || (ui.searchStations || []).find((station) => station.id === id)
        || null;
}

async function playStation(station) {
    if (!station) return;
    const track = {
        id: `radio:${station.id}`,
        title: station.name,
        artist: [station.city, station.category].filter(Boolean).join(' · '),
        thumbnail: station.logo || '',
        file_url: station.stream_url,
        is_live: true,
        hls: !!station.hls,
    };
    engine.playQueue([track]);
    store.radioRecents = [station.id, ...store.radioRecents.filter((id) => id !== station.id)].slice(0, 8);
    json('/api/music/radio/state', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ favorites: store.radioFavorites, recents: store.radioRecents }),
    }).catch(() => {});
    openPlayer();
}

async function toggleFavourite(stationId) {
    if (store.radioFavorites.includes(stationId)) {
        store.radioFavorites = store.radioFavorites.filter((id) => id !== stationId);
    } else {
        store.radioFavorites = [...store.radioFavorites, stationId].slice(-500);
    }
    try {
        await json('/api/music/radio/state', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ favorites: store.radioFavorites, recents: store.radioRecents }),
        });
    } catch (error) {
        toast(`Ulubione niezsynchronizowane: ${errorText(error)}`, 'warning');
    }
    if (ui.view === 'radio') renderRadio();
}

// ── library ────────────────────────────────────────────────────────────────

function libraryTabsHtml() {
    const tab = (id, label) => `<button type="button" class="mu-tab${ui.libTab === id ? ' active' : ''}"
        data-act="lib-tab" data-tab="${id}" role="tab" aria-selected="${ui.libTab === id}">${label}</button>`;
    return `<div class="mu-tabs" role="tablist" aria-label="Biblioteka">${tab('playlists', 'Playlisty')}${tab('server', 'Na serwerze')}</div>`;
}

function playlistsHtml() {
    const cards = store.playlists.length
        ? `<div class="mu-grid">${store.playlists.map((playlist) => cardHtml({
            image: artUrl(playlist.tracks?.[0] || {}),
            label: playlist.name,
            sub: `${playlist.tracks?.length || 0} utworów`,
            act: 'open-playlist',
            id: playlist.id,
            playlistId: playlist.id,
            coverKey: playlist.tracks?.[0] ? tkey(playlist.tracks[0]) : '',
        })).join('')}</div>`
        : emptyHtml('Nie masz jeszcze playlist.', [{ label: '+ Nowa playlista', act: 'new-playlist' }]);
    const shared = store.sharedPlaylists.length
        ? (ui.net === 'online'
            ? `<h2 class="mu-section-title">Udostępnione Tobie</h2>${store.sharedPlaylists.map((grant) => `
            <div class="mu-row" data-act="open-shared" data-id="${esc(grant.id || '')}" role="button" tabindex="0">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(grant.label || grant.resource || 'Playlista')}</div>
                    <div class="mu-row-sub">${esc(grant.owner || '')} · tylko odtwarzanie</div>
                </div>
            </div>`).join('')}`
            : `<p class="mu-muted">Udostępnione playlisty wymagają połączenia z NAS.</p>`)
        : '';
    const sync = ui.lastSync
        ? `<p class="mu-sync-line">Ostatnia synchronizacja: ${esc(new Date(ui.lastSync).toLocaleTimeString('pl-PL', { hour: '2-digit', minute: '2-digit' }))}
           · <button type="button" class="mu-chip" data-act="refresh-library">Odśwież</button></p>`
        : '';
    const top = mostPlayed(8);
    const topSection = top.length
        ? `<h2 class="mu-section-title">Najczęściej grane</h2>${top
            .map((entry) => rowHtml(entry.track, { ctx: 'library-top', sub: `${entry.count}×` }))
            .join('')}`
        : '';
    return `${sync}<button type="button" class="mu-more" data-act="new-playlist">+ Nowa playlista</button>${topSection}${cards}${shared}`;
}

function renderLibrary() {
    els.content.innerHTML = `
        <h1 class="mu-h1">Biblioteka</h1>
        ${libraryTabsHtml()}
        <div data-lib-body></div>`;
    paintLibrary();
}

function paintLibrary() {
    const body = document.querySelector('[data-lib-body]');
    if (!body) return;
    if (ui.libTab === 'server') { renderServerTab(); return; }
    body.innerHTML = playlistsHtml();
    hydrateCovers(body);
}

/** Library items become track-shaped rows so playback and menus work as usual. */
function serverTracks() {
    return (ui.server.items || []).map((item) => ({
        id: item.video_id || item.name,
        title: item.title || item.name,
        artist: item.artist || '',
        thumbnail: item.thumbnail || '',
        duration: Number(item.duration) || 0,
        file_url: item.url || '',
        size: Number(item.size) || 0,
    }));
}

function paintServerList() {
    const box = document.querySelector('[data-server-list]');
    if (!box) return;
    const needle = ui.server.query.toLowerCase();
    const tracks = serverTracks().filter((track) => !needle
        || `${track.title} ${track.artist}`.toLowerCase().includes(needle));
    setQueueContext(tracks);
    indexTracks(tracks);
    const more = !needle && ui.server.items.length < ui.server.total
        ? `<button type="button" class="mu-more" data-act="server-more">Więcej plików (${ui.server.items.length}/${ui.server.total})</button>`
        : '';
    // Group headers are emitted by the row renderer as the artist changes, so the
    // list can still be appended in chunks (a NAS library can hold thousands).
    let previousArtist = null;
    const renderRow = (track) => {
        const artist = track.artist || 'Bez wykonawcy';
        let head = '';
        if (artist !== previousArtist) {
            previousArtist = artist;
            const count = tracks.filter((item) => (item.artist || 'Bez wykonawcy') === artist).length;
            head = `<div class="mu-section-head"><h2 class="mu-section-title">${esc(artist)}</h2>`
                + `<button type="button" class="mu-chip" data-act="server-play-artist" data-artist="${esc(artist)}">▶ Wszystko (${count})</button></div>`;
        }
        return head + rowHtml(track, { ctx: 'server' });
    };
    htmlList(box, tracks, renderRow, ui.server.loading
        ? 'Wczytywanie biblioteki…'
        : needle ? 'Brak plików pasujących do filtra.'
            : 'Biblioteka na NAS jest pusta. Użyj „Pobierz na NAS” w menu utworu.');
    if (more) box.insertAdjacentHTML('beforeend', more);
}

function renderServerTab() {
    const body = document.querySelector('[data-lib-body]');
    if (!body) return;
    body.innerHTML = `
        ${ui.net === 'online' ? '' : '<p class="mu-muted">Biblioteka NAS wymaga połączenia — poniżej ostatnio wczytana lista.</p>'}
        <div class="mu-inline-search">
            <input id="mu-server-search" type="search" value="${esc(ui.server.query)}"
                   placeholder="Filtruj pliki na NAS…" aria-label="Filtruj bibliotekę NAS">
            <button type="button" class="mu-btn small" data-act="server-reload">Odśwież</button>
            <button type="button" class="mu-btn small" data-act="server-shrink" data-testid="server-shrink">Zmniejsz pliki</button>
        </div>
        <div data-server-list></div>`;
    paintServerList();
    if (!ui.server.items.length) loadServerLibrary({ reset: true }).catch(() => {});
}

async function loadServerLibrary({ reset = false } = {}) {
    if (ui.net !== 'online') {
        if (reset) toast('Biblioteka NAS wymaga połączenia', 'warning');
        return;
    }
    if (ui.server.loading) return;
    ui.server.loading = true;
    try {
        const offset = reset ? 0 : ui.server.items.length;
        const res = await json(`/api/music/library?limit=200&offset=${offset}`);
        const items = res.items || [];
        ui.server.items = reset ? items : [...ui.server.items, ...items];
        ui.server.total = Number(res.count ?? res.total ?? ui.server.items.length);
        ui.server.offset = ui.server.items.length;
        paintServerList();
    } catch (error) {
        noteNetworkError();
        const box = document.querySelector('[data-server-list]');
        if (box) box.innerHTML = errorHtml(`Nie udało się wczytać biblioteki NAS: ${errorText(error)}`, 'server-reload');
        logError('Music NAS library failed', errorText(error));
    } finally {
        ui.server.loading = false;
    }
}

async function renderPlaylistDetail() {
    const playlist = ui.activePlaylist;
    if (!playlist) { go('library'); return; }
    const tracks = playlist.tracks || [];
    indexTracks(tracks);
    setQueueContext(tracks);
    const downloaded = tracks.filter((track) => offline.hasLocal(track)).length;
    const offlineStats = playlistOfflineStats(playlist);
    const readOnly = !!playlist.read_only;
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Wstecz">←</button>
        <div class="mu-detail-head">
            ${artUrl(tracks[0] || {}) ? `<img class="mu-detail-cover" src="${esc(artUrl(tracks[0]))}" data-cover-key="${esc(tkey(tracks[0]))}" alt="" loading="lazy">` : ''}
            <div>
                <div class="mu-detail-label">${readOnly ? 'Udostępniona playlista' : 'Playlista'}</div>
                <div class="mu-detail-title">${esc(playlist.name || 'Playlista')}</div>
                <div class="mu-detail-meta">${tracks.length} utworów${offlineStats.bytes ? ` · ${fmtBytes(offlineStats.bytes)}` : ''} · <span data-playlist-download>${downloaded} z ${tracks.length} na urządzeniu</span></div>
                ${tracks.length ? `<div class="mu-meter mu-detail-meter" data-playlist-meter><i style="width:${Math.round((downloaded / tracks.length) * 100)}%"></i></div>` : ''}
            </div>
        </div>
        <div class="mu-detail-actions">
            <button type="button" class="mu-playcircle" data-act="play-playlist" aria-label="Odtwórz">▶</button>
            <button type="button" class="mu-smcircle" data-act="shuffle-playlist">Losowo</button>
            <button type="button" class="mu-smcircle" data-act="download-playlist">Pobierz na telefon</button>
            ${readOnly ? '' : '<button type="button" class="mu-smcircle" data-act="batch-to-nas">Pobierz na NAS</button>'}
            ${readOnly || !tracks.length ? '' : '<button type="button" class="mu-smcircle" data-act="export-playlist">Eksportuj ZIP</button>'}
            ${readOnly ? '' : `<button type="button" class="mu-smcircle" data-act="rename-playlist">Zmień nazwę</button>`}
            ${readOnly ? '' : `<button type="button" class="mu-smcircle" data-act="import-m3u">Import M3U</button>`}
            ${readOnly ? '' : `<button type="button" class="mu-smcircle" data-act="delete-playlist">${playlist.id === LIKED_PLAYLIST_ID ? 'Wyczyść polubienia' : 'Usuń playlistę'}</button>`}
        </div>
        ${tracks.length
            ? `<div class="mu-inline-search"><input id="mu-pl-search" type="search" value="${esc(ui.plQuery)}" placeholder="Szukaj w playliście…" aria-label="Szukaj w playliście"></div><div data-pl-tracks></div>`
            : emptyHtml('Playlista jest pusta.')}
    `;
    paintPlaylistTracks();
}

/** Filter the playlist rows in place (typing must not rebuild the view). */
function paintPlaylistTracks() {
    const box = document.querySelector('[data-pl-tracks]');
    const playlist = ui.activePlaylist;
    if (!box || !playlist) return;
    const needle = String(ui.plQuery || '').trim().toLowerCase();
    const readOnly = !!playlist.read_only;
    const tracks = (playlist.tracks || []).filter((track) => !needle
        || `${track.title || ''} ${track.artist || ''}`.toLowerCase().includes(needle));
    htmlList(box, tracks, (track) => rowHtml(track, { ctx: readOnly ? 'shared' : 'playlist' }),
        'Brak utworów pasujących do filtra.');
}

// ── downloads ──────────────────────────────────────────────────────────────

const DL_FILTERS = [
    { id: 'all', label: 'Wszystko' },
    { id: 'queue', label: 'Kolejka' },
    { id: 'failed', label: 'Błędy' },
    { id: 'pinned', label: 'Przypięte' },
];

/** Rows that still represent work (a paused row is pending, not finished). */
const DL_ACTIVE = new Set(['queued', 'downloading', 'waiting', 'paused']);

function rowPercent(row) {
    const total = Number(row.bytes_total) || 0;
    const done = Number(row.bytes) || 0;
    if (!total) return null;
    return Math.max(0, Math.min(100, Math.round((done / total) * 100)));
}

function fmtEta(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    if (!value) return '';
    return value < 90 ? `~${value} s` : `~${Math.round(value / 60)} min`;
}

function badgeFor(row) {
    const percent = rowPercent(row);
    if (row.status === 'done') return { text: fmtBytes(row.bytes), cls: '' };
    if (row.status === 'downloading') return { text: percent == null ? 'pobieranie' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'paused') return { text: percent == null ? 'wstrzymane' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'queued') return { text: 'w kolejce', cls: 'waiting' };
    if (row.status === 'waiting') return { text: row.retry ? 'ponawiam' : 'brak miejsca', cls: row.retry ? 'waiting' : 'failed' };
    if (row.status === 'cancelled') return { text: 'anulowano', cls: 'failed' };
    if (row.status === 'failed') return { text: 'błąd', cls: 'failed' };
    return null;
}

/** Second line of a download row: artist, size, transfer rate, error. */
function downloadSub(row) {
    const parts = [];
    if (row.source === 'nas') parts.push('z NAS');
    if (row.track?.artist) parts.push(row.track.artist);
    if (row.pinned) parts.push('przypięte');
    if (row.status === 'downloading' || row.status === 'paused') {
        const total = Number(row.bytes_total) || 0;
        const done = Number(row.bytes) || 0;
        if (total) parts.push(`${fmtBytes(done)} / ${fmtBytes(total)}`);
        else if (done) parts.push(fmtBytes(done));
        if (row.status === 'downloading' && row.rate > 0) parts.push(`${fmtBytes(row.rate)}/s`);
        const eta = row.status === 'downloading' ? fmtEta(row.eta) : '';
        if (eta) parts.push(eta);
    }
    if (row.error) parts.push(row.error);
    return parts.join(' · ');
}

function downloadTotals(rows) {
    let bytes = 0;
    let bytesTotal = 0;
    let rate = 0;
    let eta = 0;
    let done = 0;
    let active = 0;
    let failed = 0;
    rows.forEach((row) => {
        const total = Number(row.bytes_total) || Number(row.bytes) || 0;
        const have = Number(row.bytes) || 0;
        bytes += have;
        bytesTotal += total;
        if (row.status === 'done') { done += 1; return; }
        if (row.status === 'failed' || (row.status === 'waiting' && row.retry)) failed += 1;
        if (!DL_ACTIVE.has(row.status)) return;
        active += 1;
        rate += Number(row.rate) || 0;
        if (row.eta) eta = Math.max(eta, Number(row.eta) || 0);
    });
    return { bytes, bytesTotal, rate, eta, done, active, failed, total: rows.length };
}

function downloadBarHtml(rows = offline.downloadsSnapshot()) {
    const sum = downloadTotals(rows);
    const paused = offline.isPaused();
    const parts = [`${sum.done}/${sum.total} na urządzeniu`];
    if (sum.bytesTotal > sum.bytes) parts.push(`${fmtBytes(sum.bytes)} z ${fmtBytes(sum.bytesTotal)}`);
    else if (sum.bytes) parts.push(fmtBytes(sum.bytes));
    if (sum.rate > 0) parts.push(`${fmtBytes(sum.rate)}/s`);
    if (sum.eta) parts.push(fmtEta(sum.eta));
    if (!sum.active && !sum.failed) parts.push('wszystko gotowe');
    const label = paused ? 'Wznów' : 'Wstrzymaj';
    return `
        <div class="mu-dlbar" data-dl-bar>
            <div class="mu-dlbar-main"><span data-dl-bar-text>${esc(parts.join(' · '))}</span></div>
            <div class="mu-dlbar-actions">
                ${sum.failed ? '<button type="button" class="mu-btn small" data-act="retry-failed">Ponów</button>' : ''}
                ${sum.active || paused ? `<button type="button" class="mu-btn small" data-act="${paused ? 'resume-downloads' : 'pause-downloads'}">${label}</button>` : ''}
            </div>
        </div>`;
}

function storagePercent() {
    const storage = offline.storageInfo();
    return storage?.quota ? Math.min(100, (storage.usage / storage.quota) * 100) : 0;
}

function storageText() {
    const storage = offline.storageInfo();
    const music = `muzyka: ${fmtBytes(offline.totalBytes())}`;
    const where = storage ? `${fmtBytes(storage.usage)} z ${fmtBytes(storage.quota)} wykorzystane` : 'Brak danych o pamięci';
    const cap = offline.maxBytes();
    return `${where} · ${music}${cap ? ` · limit ${fmtBytes(cap)}` : ''}`;
}

/** Why the queue is paused, in the user's language. */
function pauseReasonText() {
    const reason = offline.pauseReason();
    if (reason === 'quota') return 'pamięć urządzenia prawie pełna';
    if (reason === 'cap') return 'osiągnięto limit z Ustawień';
    if (reason === 'wifi') return 'czekam na Wi-Fi (tryb „tylko Wi-Fi”)';
    return 'ręcznie';
}

function renderDownloadRow(row) {
    const percent = rowPercent(row);
    const badge = badgeFor(row);
    const showBar = row.status === 'downloading' || row.status === 'paused';
    const art = artUrl(row.track);
    return `
        <div class="mu-row idle-hidden" data-act="play-download" data-key="${esc(row.key)}" data-dl-key="${esc(row.key)}" data-dl-status="${esc(row.status)}" role="button" tabindex="0">
            ${art ? `<img class="mu-row-art" src="${esc(art)}" data-cover-key="${esc(row.key)}" alt="" loading="lazy">` : '<span class="mu-row-art" aria-hidden="true"></span>'}
            <div class="mu-row-main">
                <div class="mu-row-title">${esc(row.track?.title || row.key)}</div>
                <div class="mu-row-sub" data-dl-sub>${esc(downloadSub(row))}</div>
                <div class="mu-dl-line" data-dl-line ${showBar ? '' : 'hidden'} role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent == null ? 0 : percent}" aria-label="Postęp pobierania"><i data-dl-fill style="width:${percent == null ? 0 : percent}%"></i></div>
            </div>
            ${badge ? `<span class="mu-row-badge ${esc(badge.cls)}" data-dl-badge>${esc(badge.text)}</span>` : ''}
            <button type="button" class="mu-row-more" data-act="download-menu" data-key="${esc(row.key)}" aria-label="Opcje pobrania">⋮</button>
        </div>`;
}

function filterDownloads(rows) {
    const needle = ui.dlQuery.trim().toLowerCase();
    let out = rows;
    if (ui.dlFilter === 'queue') out = out.filter((row) => DL_ACTIVE.has(row.status));
    else if (ui.dlFilter === 'failed') out = out.filter((row) => row.status === 'failed' || row.status === 'cancelled' || (row.status === 'waiting' && row.retry));
    else if (ui.dlFilter === 'pinned') out = out.filter((row) => row.pinned);
    if (needle) {
        out = out.filter((row) => `${row.track?.title || ''} ${row.track?.artist || ''}`.toLowerCase().includes(needle));
    }
    if (ui.dlSort === 'az') {
        return out.slice().sort((a, b) => String(a.track?.title || '').localeCompare(String(b.track?.title || ''), 'pl'));
    }
    if (ui.dlSort === 'size') {
        return out.slice().sort((a, b) => (Number(b.bytes) || 0) - (Number(a.bytes) || 0));
    }
    return out;
}

function downloadListHtml(rows, all) {
    if (!rows.length) {
        if (!all.length) {
            return emptyHtml(navigator.onLine === false
                ? 'Brak pobranych utworów, a jesteś offline. Wróć do sieci albo dodaj utwory do playlisty — pobiorą się automatycznie.'
                : 'Nic nie jest jeszcze pobrane. Utwory z playlist pobierają się automatycznie.');
        }
        return emptyHtml('Brak pobrań w tym filtrze.');
    }
    return `<div class="mu-dl-list">${rows.map(renderDownloadRow).join('')}</div>`;
}

const NAS_INDEX_MS = 60_000;
let _nasIndexAt = 0;
const DEVICE_STATE_MS = 5 * 60_000;
let _deviceStateAt = 0;

/**
 * How many tracks this account last reported having on a phone — the only hint a
 * device has left when "clear history + site data" wiped its localStorage.
 */
async function loadDeviceState() {
    try {
        const cfg = await json('/api/music/config');
        const count = Number(cfg.device_count) || 0;
        const changed = count !== (Number(ui.deviceCount) || 0);
        ui.deviceCount = count;
        if (changed && ui.view === 'downloads') renderDownloads();
    } catch { /* offline — the local marker is all we have */ }
}

/** Tell the NAS how many downloads this device holds (throttled). */
async function reportDeviceCount() {
    if (Date.now() - _deviceStateAt < DEVICE_STATE_MS) return;
    _deviceStateAt = Date.now();
    try {
        await apiPost('/api/music/device-state', { count: offline.stats().count });
    } catch { /* offline */ }
}

/**
 * The NAS library is the cheapest source for a download that went missing on the
 * device, so its index is loaded at boot and refreshed when Downloads opens.
 */
async function loadNasIndex({ force = false } = {}) {
    if (ui.net !== 'online') return 0;
    if (!force && Date.now() - _nasIndexAt < NAS_INDEX_MS) return -1;
    _nasIndexAt = Date.now();
    try {
        const res = await json('/api/music/library?limit=5000');
        return offline.setNasLibrary(res.items || []);
    } catch {
        return 0;   // the restore path simply falls back to the stream
    }
}

/** Repaint only the list body (search/sort keystrokes must not rebuild the view). */
function paintDownloadList() {
    const body = document.querySelector('[data-dl-list-body]');
    if (!body) return;
    const all = offline.downloadsSnapshot();
    body.innerHTML = downloadListHtml(filterDownloads(all), all);
    hydrateCovers(body);
}

function renderDownloads() {
    const all = offline.downloadsSnapshot();
    const rows = filterDownloads(all);
    const done = all.filter((row) => row.status === 'done' && row.track);
    setQueueContext(done.map((row) => row.track));
    const paused = offline.isPaused();
    const stats = offline.stats();
    const offlineOnly = !!engine.offlineOnly;
    const filterChips = DL_FILTERS.map((filter) => `<button type="button" class="mu-chip${ui.dlFilter === filter.id ? ' active' : ''}" data-act="dl-filter" data-filter="${filter.id}" role="tab" aria-selected="${ui.dlFilter === filter.id}">${filter.label}</button>`).join('');
    const sortOptions = [['recent', 'Najnowsze'], ['az', 'A–Z'], ['size', 'Rozmiar']]
        .map(([value, label]) => `<option value="${value}"${ui.dlSort === value ? ' selected' : ''}>${label}</option>`).join('');
    // A device that never agreed to mirroring (fresh install, or data cleared
    // including localStorage) is asked once instead of downloading everything.
    const lost = offline.needsMirrorDecision() || offline.downloadsLost();
    const hadBefore = Math.max(offline.lastKnownCount(), Number(ui.deviceCount) || 0);
    const statsRow = offline.stats();
    const persistNotice = !statsRow.persisted && (Number(statsRow.bytes) || 0) > 50 * 1024 * 1024
        && localStorage.getItem('ethos.music.persistNotice') !== '1';
    els.content.innerHTML = `
        <h1 class="mu-h1">Pobrane</h1>
        ${lost ? `<div class="mu-settings-card" data-testid="dl-lost">
            <h3>${hadBefore ? 'Pobrane pliki zniknęły' : 'Pobrać playlisty na to urządzenie?'}</h3>
            <p>${hadBefore
                ? `Na tym koncie było ostatnio ${hadBefore} utworów na telefonie (czyszczenie danych
                   przeglądarki albo reinstalacja). Nic nie zostało pobrane ponownie — wybierz, co zrobić.`
                : 'Nic nie jest jeszcze pobrane, a automatyczne pobieranie playlist jest włączone.'}</p>
            <div class="mu-dl-filters">
                <button type="button" class="mu-btn small" data-act="nas-restore">${hadBefore ? 'Odtwórz z NAS' : 'Pobierz z NAS'}</button>
                <button type="button" class="mu-btn small" data-act="lost-again">Pobierz z YouTube</button>
                <button type="button" class="mu-chip" data-act="mirror-off">Nie pobieraj na to urządzenie</button>
            </div>
        </div>` : ''}
        ${persistNotice ? `<p class="mu-dl-pause" data-testid="dl-persist-notice">
            System może usunąć pobrane pliki przy braku miejsca — włącz trwałe przechowywanie.
            <button type="button" class="mu-btn small" data-act="persist-request">Ustaw trwałe</button>
            <button type="button" class="mu-chip" data-act="dismiss-persist-notice">Ukryj</button>
        </p>` : ''}
        ${downloadBarHtml(all)}
        ${paused ? `<p class="mu-dl-pause">Pobieranie wstrzymane: ${esc(pauseReasonText())}.</p>` : ''}
        <div class="mu-inline-search">
            <input id="mu-dl-search" type="search" value="${esc(ui.dlQuery)}"
                   placeholder="Szukaj w pobranych…" aria-label="Szukaj w pobranych">
            <select id="mu-dl-sort" aria-label="Sortowanie pobranych">${sortOptions}</select>
        </div>
        <div class="mu-dl-filters" role="tablist" aria-label="Filtr pobrań">
            ${filterChips}
            <button type="button" class="mu-chip${offlineOnly ? ' active' : ''}" data-act="toggle-offline-only"
                    aria-pressed="${offlineOnly}">Tylko z urządzenia</button>
            ${done.length ? '<button type="button" class="mu-chip play" data-act="play-downloads">▶ Odtwórz pobrane</button>' : ''}
        </div>
        <div data-dl-list-body>${downloadListHtml(rows, all)}</div>
        <div class="mu-settings-card">
            <h3>Miejsce na urządzeniu</h3>
            <div class="mu-meter" data-storage-meter><i></i></div>
            <p data-storage-text>${esc(storageText())}</p>
            <p>${stats.count} utworów na telefonie · pobieranie jest najszybsze przy otwartej aplikacji.</p>
            <p data-testid="dl-persist-state">Trwałe przechowywanie: <strong>${statsRow.persisted ? 'tak' : 'nie'}</strong>
                ${statsRow.persisted ? '' : '<button type="button" class="mu-btn small" data-act="persist-request">Ustaw trwałe</button>'}</p>
            <p>Czyszczenie danych witryny usuwa pobrane pliki — po nim użyj „Sprawdź pobrane” albo
               „Odtwórz z NAS” (pliki z NAS kopiują się bez pobierania z YouTube).</p>
        </div>
    `;
    patchStorageUi();
    hydrateCovers(els.content);
    loadNasIndex().catch(() => {});
    loadDeviceState().catch(() => {});
    reportDeviceCount().catch(() => {});
}

/** Paint the rows and the sticky bar without touching the DOM structure. */
function patchDownloads() {
    const index = new Map(offline.downloadsSnapshot().map((row) => [row.key, row]));
    let stale = false;
    document.querySelectorAll('[data-dl-key]').forEach((el) => {
        const row = index.get(el.dataset.dlKey);
        if (!row) { stale = true; return; }
        if ((el.dataset.dlStatus || '') !== row.status) { stale = true; return; }
        const percent = rowPercent(row);
        const badge = badgeFor(row);
        const badgeEl = el.querySelector('[data-dl-badge]');
        if (badgeEl && badge) badgeEl.textContent = badge.text;
        const subEl = el.querySelector('[data-dl-sub]');
        if (subEl) subEl.textContent = downloadSub(row);
        const line = el.querySelector('[data-dl-line]');
        const fill = el.querySelector('[data-dl-fill]');
        const showBar = row.status === 'downloading' || row.status === 'paused';
        if (line) line.hidden = !showBar;
        if (line) line.setAttribute('aria-valuenow', String(percent == null ? 0 : percent));
        if (fill) fill.style.width = `${percent == null ? 0 : percent}%`;
    });
    if (stale) { renderView(); return; }
    patchDownloadBar();
    patchStorageUi();
}

function patchDownloadBar() {
    const bar = document.querySelector('[data-dl-bar]');
    if (!bar) return;
    const fresh = document.createElement('div');
    fresh.innerHTML = downloadBarHtml();
    const next = fresh.firstElementChild;
    if (!next) return;
    bar.replaceWith(next);
}

function patchStorageUi() {
    document.querySelectorAll('[data-storage-meter] i').forEach((el) => { el.style.width = `${storagePercent().toFixed(1)}%`; });
    document.querySelectorAll('[data-storage-text]').forEach((el) => { el.textContent = storageText(); });
}

// ── settings ───────────────────────────────────────────────────────────────

function verifyText() {
    const verify = ui.verify;
    if (!verify) return 'Pobrane nie było jeszcze sprawdzane na tym urządzeniu.';
    const when = new Date(verify.at).toLocaleString('pl-PL', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
    return verify.missing
        ? `Ostatnie sprawdzenie ${when}: ${verify.checked} plików, ${verify.missing} do ponownego pobrania.`
        : `Ostatnie sprawdzenie ${when}: ${verify.checked} plików, wszystko na miejscu.`;
}

/** Fill the verify line from IndexedDB once per render (no view rebuild). */
async function hydrateVerifyLine() {
    if (ui.verify) return;
    const stored = await offline.lastVerify().catch(() => null);
    if (!stored || ui.verify) return;
    ui.verify = stored;
    document.querySelectorAll('[data-verify-line]').forEach((el) => { el.textContent = verifyText(); });
}

/** "Konserwacja": orphans (left every playlist) are kept until the user decides. */
function renderMaintenance() {
    const rows = offline.orphans();
    const stats = offline.stats();
    const bytes = rows.reduce((sum, row) => sum + (Number(row.bytes) || 0), 0);
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Wstecz">←</button>
        <h1 class="mu-h1">Konserwacja</h1>
        <p class="mu-muted">Utwory, które wypadły ze wszystkich playlist, <strong>zostają na telefonie</strong>.
        Miejsce zwalnia się dopiero tutaj — nic nie znika samo.</p>
        <div class="mu-settings-card">
            <p><strong>${rows.length}</strong> poza playlistami · ${esc(fmtBytes(bytes))}</p>
            <p>Trwałe: ${esc(stats.persisted ? 'tak' : 'nie')} · magazyn: ${esc(stats.store === 'opfs' ? 'OPFS' : 'IndexedDB')} · pliki: ${stats.count}</p>
            <p data-verify-line>${esc(verifyText())}</p>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="verify-downloads">Sprawdź pobrane</button>
                ${rows.length ? '<button type="button" class="mu-btn small danger" data-act="orphans-clear">Usuń wszystkie sieroty</button>' : ''}
            </div>
        </div>
        ${rows.length ? `<div class="mu-dl-list">${rows.map((row) => `
            <div class="mu-row idle-hidden" data-act="play-download" data-key="${esc(row.key)}" role="button" tabindex="0">
                ${artUrl(row.track) ? `<img class="mu-row-art" src="${esc(artUrl(row.track))}" data-cover-key="${esc(row.key)}" alt="" loading="lazy">` : '<span class="mu-row-art" aria-hidden="true"></span>'}
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(row.track?.title || row.key)}</div>
                    <div class="mu-row-sub">${esc(row.track?.artist || '')}${row.pinned ? ' · przypięte' : ''} · ${esc(fmtBytes(row.bytes))}</div>
                </div>
                <button type="button" class="mu-row-more" data-act="orphan-keep" data-key="${esc(row.key)}" aria-label="Zostaw na stałe">🔒</button>
                <button type="button" class="mu-row-more" data-act="orphan-delete" data-key="${esc(row.key)}" aria-label="Usuń z urządzenia">🗑</button>
            </div>`).join('')}</div>`
            : emptyHtml('Nic nie czeka na decyzję — wszystkie pobrania są w playlistach.')}
    `;
    hydrateCovers(els.content);
    hydrateVerifyLine().catch(() => {});
}

function renderSettings() {
    const runnable = offline.downloadsSnapshot().filter((row) => DL_ACTIVE.has(row.status)).length;
    const paused = offline.isPaused();
    const stats = offline.stats();
    const eq = engine.eqState();
    const eqPreset = ui.eqPreset || 'flat';
    const capMb = Math.round(offline.maxBytes() / (1024 * 1024));
    els.content.innerHTML = `
        <h1 class="mu-h1">Ustawienia</h1>
        <div class="mu-settings-card">
            <h3>Muzyka offline</h3>
            <p>Każdy utwór z playlisty jest pobierany na to urządzenie i znika, gdy usuniesz go ze wszystkich playlist.</p>
            <div class="mu-toggle-row">
                <span>Pobieraj playlisty automatycznie</span>
                <input type="checkbox" id="mu-auto-offline" ${offline.isAutoDownload() ? 'checked' : ''} aria-label="Pobieraj playlisty automatycznie">
            </div>
            <div class="mu-toggle-row">
                <span>Równoległe pobierania</span>
                <select id="mu-parallel" class="mu-select" aria-label="Ile utworów pobierać równolegle">
                    ${[1, 2, 4, 6].map((n) => `<option value="${n}" ${offline.downloadParallelism() === n ? 'selected' : ''}>${n}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Tylko Wi-Fi (pauza na LTE)</span>
                <input type="checkbox" id="mu-wifi-only" ${offline.isWifiOnly() ? 'checked' : ''} aria-label="Pobieraj tylko przez Wi-Fi">
            </div>
            <div class="mu-toggle-row">
                <span>Ile utworów z playlisty pobierać</span>
                <select id="mu-prefetch" class="mu-select" aria-label="Ile utworów z playlisty pobierać">
                    ${[0, 10, 25, 50, 100].map((n) => `<option value="${n}" ${offline.prefetchPerPlaylist() === n ? 'selected' : ''}>${n === 0 ? 'wszystkie' : `pierwsze ${n}`}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Limit miejsca na muzykę (MB, 0 = brak)</span>
                <input type="number" id="mu-cap" class="mu-select" min="0" step="250" value="${capMb}" aria-label="Limit miejsca na muzykę w megabajtach">
            </div>
            <div class="mu-meter" data-storage-meter><i></i></div>
            <p data-storage-text>${esc(storageText())}</p>
            <div class="mu-durability" data-durability>
                <p><strong>Trwałe na urządzeniu:</strong> ${esc(stats.persisted ? 'tak' : 'jeszcze nie — zainstaluj aplikację i korzystaj z niej regularnie')}</p>
                <p><strong>Magazyn:</strong> ${esc(stats.store === 'opfs' ? 'pliki OPFS' : 'IndexedDB (fallback)')} · ${stats.count} plików${stats.orphaned ? ` · ${stats.orphaned} poza playlistami` : ''}</p>
                <p data-verify-line>${esc(verifyText())}</p>
                <div class="mu-row-actions">
                    <button type="button" class="mu-btn small" data-act="verify-downloads">Sprawdź pobrane</button>
                    <button type="button" class="mu-btn small" data-act="open-maintenance">Konserwacja${stats.orphaned ? ` (${stats.orphaned})` : ''}</button>
                </div>
            </div>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="${paused ? 'resume-downloads' : 'pause-downloads'}" ${runnable || paused ? '' : 'disabled'}>${paused ? 'Wznów pobieranie' : 'Wstrzymaj pobieranie'}</button>
                <button type="button" class="mu-btn small" data-act="open-downloads">Pobrane</button>
                <button type="button" class="mu-btn small danger" data-act="clear-downloads">Wyczyść pobrane</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Korektor</h3>
            <p>Pięć pasm + normalizacja głośności (WebAudio). ${eq.supported ? '' : 'Ta przeglądarka nie ma WebAudio — korektor jest niedostępny.'}</p>
            <div class="mu-toggle-row">
                <span>Włączony</span>
                <input type="checkbox" id="mu-eq-on" ${eq.on ? 'checked' : ''} aria-label="Korektor włączony">
            </div>
            <div class="mu-toggle-row">
                <span>Preset</span>
                <select id="mu-eq-preset" class="mu-select" aria-label="Preset korektora">
                    ${Object.entries(EQ_PRESETS).map(([id, preset]) => `<option value="${id}" ${eqPreset === id ? 'selected' : ''}>${esc(preset.label)}</option>`).join('')}
                </select>
            </div>
            <div class="mu-toggle-row">
                <span>Normalizacja</span>
                <input type="checkbox" id="mu-eq-norm" ${eq.normalize ? 'checked' : ''} aria-label="Normalizacja głośności">
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>Wygląd</h3>
            <p>Motyw jasny, ciemny albo automatyczny (z systemu) — wspólny z resztą EthOS na tym urządzeniu.</p>
            <button type="button" class="mu-btn small" data-act="toggle-theme">Zmień motyw</button>
        </div>
        <div class="mu-settings-card">
            <h3>Konto</h3>
            <p>Zalogowany jako <strong>${esc(getCurrentClaims()?.username || '')}</strong>. Wylogowanie usuwa token z tego urządzenia; pobrane pliki zostają.</p>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="install-app" ${ui.installPrompt ? '' : 'hidden'}>Zainstaluj aplikację</button>
                <button type="button" class="mu-btn small danger" data-act="logout">Wyloguj</button>
            </div>
        </div>
        <div class="mu-settings-card">
            <h3>O aplikacji</h3>
            <p>EthOS Music PWA — telefon korzysta z tego samego konta i biblioteki co aplikacja na komputerze. Odtwarzanie w tle działa przez Media Session; przy braku sieci grają pobrane playlisty i odcinki.</p>
        </div>
    `;
    const toggle = $('mu-auto-offline');
    if (toggle) {
        toggle.addEventListener('change', () => {
            offline.setAutoDownload(toggle.checked);
            if (toggle.checked) {
                offline.syncPlaylists(store.playlists);
                toast('Playlisty będą pobierane na to urządzenie');
            }
        });
    }
    const parallel = $('mu-parallel');
    if (parallel) {
        parallel.addEventListener('change', () => {
            const value = offline.setDownloadParallelism(Number(parallel.value));
            toast(value === 1 ? 'Pobieranie po kolei' : `Pobieranie po ${value} równolegle`);
        });
    }
    const wifi = $('mu-wifi-only');
    if (wifi) {
        wifi.addEventListener('change', () => {
            offline.setWifiOnly(wifi.checked);
            toast(wifi.checked ? 'Pobieranie tylko przez Wi-Fi' : 'Pobieranie może używać danych mobilnych');
            renderSettings();
        });
    }
    const prefetch = $('mu-prefetch');
    if (prefetch) {
        prefetch.addEventListener('change', () => {
            const value = offline.setPrefetchPerPlaylist(Number(prefetch.value));
            toast(value ? `Z playlisty pobieram pierwsze ${value} utworów` : 'Z playlisty pobieram wszystkie utwory');
            offline.syncPlaylists(store.playlists).catch(() => {});
        });
    }
    const cap = $('mu-cap');
    if (cap) {
        cap.addEventListener('change', () => {
            const value = offline.setMaxBytes(Math.max(0, Number(cap.value) || 0) * 1024 * 1024);
            toast(value ? `Limit pobierania: ${fmtBytes(value)}` : 'Limit pobierania wyłączony');
        });
    }
    const eqOn = $('mu-eq-on');
    if (eqOn) {
        eqOn.addEventListener('change', () => {
            engine.setEq({ on: eqOn.checked });
            toast(eqOn.checked ? 'Korektor włączony' : 'Korektor wyłączony');
        });
    }
    const eqPresetSelect = $('mu-eq-preset');
    if (eqPresetSelect) {
        eqPresetSelect.addEventListener('change', () => {
            const preset = EQ_PRESETS[eqPresetSelect.value] || EQ_PRESETS.flat;
            ui.eqPreset = eqPresetSelect.value;
            engine.setEq({ on: true, bands: preset.bands });
            toast(`Korektor: ${preset.label}`);
            renderSettings();
        });
    }
    const eqNorm = $('mu-eq-norm');
    if (eqNorm) {
        eqNorm.addEventListener('change', () => {
            engine.setEq({ normalize: eqNorm.checked });
            toast(eqNorm.checked ? 'Normalizacja włączona' : 'Normalizacja wyłączona');
        });
    }
    hydrateVerifyLine().catch(() => {});
}

// ── diagnostics ("?view=diagnostics" / ⋯ menu) ────────────────────────────

function bootTiming() {
    try {
        const nav = performance.getEntriesByType('navigation')[0];
        if (!nav) return null;
        return {
            domContentLoaded: Math.round(nav.domContentLoadedEventEnd || 0),
            load: Math.round(nav.loadEventEnd || 0),
        };
    } catch { return null; }
}

function renderDiagnostics() {
    const stats = offline.stats();
    const storage = offline.storageInfo();
    const timing = bootTiming();
    const sw = 'serviceWorker' in navigator ? (navigator.serviceWorker.controller ? 'kontroluje stronę' : 'zarejestrowany, bez kontroli') : 'brak';
    const ring = ui.errors.slice(-5).reverse();
    const rows = [
        ['Aplikacja', `${location.host} · ${navigator.userAgent.includes('Android') ? 'Android' : 'desktop'} · ${screen.width}×${screen.height}`],
        ['Sieć', `${ui.net}${navigator.onLine ? '' : ' (offline)'}`],
        ['Trwałe miejsce', stats.persisted ? 'tak' : 'nie'],
        ['Magazyn', `${stats.store === 'opfs' ? 'OPFS' : 'IndexedDB'} · ${stats.count} plików · ${fmtBytes(stats.bytes)}${stats.orphaned ? ` · ${stats.orphaned} sierot` : ''}`],
        ['Quota', storage?.quota ? `${fmtBytes(storage.usage)} z ${fmtBytes(storage.quota)}` : 'brak danych'],
        ['Ostatnia weryfikacja', verifyText()],
        ['Boot', timing ? `DCL ${timing.domContentLoaded} ms · load ${timing.load} ms` : 'brak danych'],
        ['Service worker', sw],
        ['Błędy połączenia', ring.length ? ring.map((e) => `${new Date(e.at).toLocaleTimeString('pl-PL')} ${e.net}`).join(' · ') : 'brak'],
        ['Wersja', ui.appVersion || '—'],
    ];
    const report = rows.map(([label, value]) => `${label}: ${value}`).join('\n');
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Wstecz">←</button>
        <h1 class="mu-h1">Diagnostyka</h1>
        <p class="mu-muted">Stan urządzenia i aplikacji. „Kopiuj raport” wkleja go do zgłoszenia błędu.</p>
        <div class="mu-settings-card">
            ${rows.map(([label, value]) => `<div class="mu-diag-row"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('')}
        </div>
        <div class="mu-settings-card">
            <h3>Magazyn pobranych plików</h3>
            <p data-testid="diag-persist">Trwałe przechowywanie: <strong>${stats.persisted ? 'tak' : 'nie'}</strong>
                ${stats.persisted
                    ? '— system nie usunie pobranych plików przy braku miejsca.'
                    : '— przeglądarka może usunąć pobrane pliki pod presją miejsca.'}</p>
            ${stats.persisted ? '' : '<button type="button" class="mu-btn small" data-act="persist-request">Ustaw trwałe przechowywanie</button>'}
            <p class="mu-muted">Czyszczenie danych witryny usuwa pliki mimo tego ustawienia. Po nim
                „Sprawdź pobrane” odtworzy je z NAS, zanim cokolwiek poleci z YouTube.</p>
        </div>
        <div class="mu-row-actions">
            <button type="button" class="mu-btn small" data-act="copy-diagnostics">Kopiuj raport</button>
            <button type="button" class="mu-btn small" data-act="verify-downloads">Sprawdź pobrane</button>
            <button type="button" class="mu-btn small" data-act="probe-net">Sprawdź NAS</button>
        </div>
    `;
    ui.diagReport = report;
    json('/api/system/version').then((info) => {
        ui.appVersion = String(info?.version || info?.app_version || '');
        const el = document.querySelector('[data-diag-version]');
        if (el) el.textContent = ui.appVersion;
    }).catch(() => {});
}

// ── Web Share Target ("udostępnij do EthOS Music") ─────────────────────────

function sharedYoutubeId(text) {
    const match = /(?:youtu\.be\/|v=|shorts\/|embed\/)([A-Za-z0-9_-]{11})/.exec(String(text || ''));
    return match ? match[1] : '';
}

function sharedTrack({ url, text, title }) {
    const raw = String(url || '').trim();
    const haystack = raw || String(text || '');
    const yt = sharedYoutubeId(haystack);
    if (yt) {
        return { id: yt, title: String(title || '').trim() || 'Udostępniony utwór', artist: '', thumbnail: '', file_url: '' };
    }
    if (/^https?:\/\//i.test(raw)) {
        return { id: '', title: String(title || '').trim() || 'Udostępniony plik', artist: '', thumbnail: '', file_url: raw };
    }
    return null;
}

function handleSharedLink(payload) {
    const track = sharedTrack(payload);
    if (!track) { toast('Nie rozpoznałem tego linku', 'warning'); return; }
    indexTracks([track]);
    const nodes = [
        sheetButton('Odtwórz teraz', () => { engine.playQueue([track]); openPlayer(); }),
        sheetButton('Pobierz na to urządzenie', () => {
            if (isEpisode(track)) offline.downloadEpisode(track);
            else offline.downloadTrack(track);
            toast('Pobieranie dodane do kolejki');
        }),
        sheetButton('Dodaj do playlisty', () => pickPlaylist(track)),
    ];
    if (track.id) nodes.push(sheetButton('Pobierz na NAS (m4a)', () => downloadToNas(track)));
    openSheet(track.title, nodes);
}

// ── sheets / prompts ───────────────────────────────────────────────────────

function openSheet(title, nodes) {
    els.sheetTitle.textContent = title;
    els.sheetBody.replaceChildren(...nodes);
    els.sheet.hidden = false;
}

function closeSheet() {
    els.sheet.hidden = true;
    els.sheetBody.replaceChildren();
}

function promptText(title, placeholder = '') {
    return new Promise((resolve) => {
        const input = document.createElement('input');
        input.className = 'mu-sheet-input';
        input.type = 'text';
        input.placeholder = placeholder;
        const ok = document.createElement('button');
        ok.type = 'button';
        ok.className = 'mu-btn primary';
        ok.textContent = 'Zapisz';
        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'mu-btn';
        cancel.textContent = 'Anuluj';
        const finish = (value) => { closeSheet(); resolve(value); };
        ok.addEventListener('click', () => finish(input.value.trim()));
        cancel.addEventListener('click', () => finish(''));
        input.addEventListener('keydown', (event) => { if (event.key === 'Enter') finish(input.value.trim()); });
        openSheet(title, [input, ok, cancel]);
        setTimeout(() => input.focus(), 60);
    });
}

function sheetButton(label, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'mu-sheet-item';
    button.textContent = label;
    button.addEventListener('click', () => { closeSheet(); onClick(); });
    return button;
}

function openRowMenu(track, ctx) {
    if (!track) return;
    const nodes = [
        sheetButton('Odtwórz teraz', () => engine.playQueue([track])),
        sheetButton('Odtwórz następne', () => engine.playNext(track)),
        sheetButton('Dodaj do kolejki', () => engine.addToQueue(track)),
        sheetButton('Dodaj do playlisty', () => pickPlaylist(track)),
    ];
    if (!isEpisode(track) && !track.is_live && track.id && ctx !== 'server') {
        nodes.push(sheetButton('Pobierz na NAS (m4a)', () => downloadToNas(track)));
    }
    if (!track.is_live && downloadSrc(track)) {
        nodes.push(sheetButton('Eksportuj do telefonu', () => exportTrack(track)));
    }
    if (isEpisode(track) && ctx !== 'live') {
        nodes.push(sheetButton('Oznacz jako przesłuchane', () => markEpisodePlayed(tkey(track))));
        if (track.chapters_url) nodes.push(sheetButton('Rozdziały', () => openChapters(track)));
    }
    if (!track.is_live) {
        nodes.push(sheetButton(offline.hasLocal(track) ? 'Usuń z tego urządzenia' : 'Pobierz na to urządzenie', async () => {
            if (offline.hasLocal(track)) {
                await offline.deleteDownload(track);
                toast('Usunięto z urządzenia');
            } else if (isEpisode(track)) {
                offline.downloadEpisode(track);
                toast('Pobieranie odcinka…');
            } else {
                offline.downloadTrack(track);
                toast('Pobieranie utworu…');
            }
            if (ui.view === 'downloads') renderDownloads();
        }));
    }
    if (ctx === 'playlist' && ui.activePlaylist && !ui.activePlaylist.read_only) {
        const playlistTracks = ui.activePlaylist.tracks || [];
        const index = playlistTracks.findIndex((item) => tkey(item) === tkey(track));
        if (index > 0) {
            nodes.push(sheetButton('Przesuń w górę', () => reorderPlaylist(index, index - 1)));
        }
        if (index >= 0 && index < playlistTracks.length - 1) {
            nodes.push(sheetButton('Przesuń w dół', () => reorderPlaylist(index, index + 1)));
        }
        nodes.push(sheetButton('Usuń z playlisty', () => removeFromPlaylist(track)));
    }
    if (ctx === 'liked') {
        nodes.push(sheetButton('Usuń z polubionych', () => toggleLike(track)));
    }
    openSheet(track.title || 'Utwór', nodes);
}

function openDownloadMenu(key) {
    const row = offline.rowFor(key);
    if (!row) return;
    const nodes = [];
    if (row.status === 'done') {
        nodes.push(sheetButton('Odtwórz', () => engine.playQueue([row.track])));
    }
    if (row.status === 'downloading') {
        nodes.push(sheetButton('Anuluj pobieranie', async () => {
            await offline.cancelDownload(key);
            toast('Pobieranie anulowane — utwór został na liście');
        }));
    }
    if (row.status === 'queued' || row.status === 'downloading') {
        nodes.push(sheetButton('Wstrzymaj wszystkie pobrania', async () => {
            await offline.pauseDownloads('manual');
            toast('Pobieranie wstrzymane');
        }));
    }
    if (['paused', 'cancelled', 'failed', 'waiting'].includes(row.status)) {
        nodes.push(sheetButton('Wznów pobieranie', () => { offline.retryDownload(key); toast('Wznowiono pobieranie'); }));
    }
    if (row.track && !row.track.is_live && downloadSrc(row.track)) {
        nodes.push(sheetButton('Eksportuj do telefonu', () => exportTrack(row.track)));
    }
    nodes.push(sheetButton(row.status === 'done' ? 'Usuń z urządzenia' : 'Usuń z urządzenia (bez możliwości wznowienia)', async () => {
        await offline.deleteDownload(key);
        toast('Usunięto z urządzenia');
    }));
    openSheet(row.track?.title || 'Pobrane', nodes);
}

async function pickPlaylist(track) {
    const nodes = store.playlists.map((playlist) => sheetButton(playlist.name, async () => {
        try {
            await json(`/api/music/playlists/${playlist.id}/tracks`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ track }),
            });
            playlist.tracks = playlist.tracks || [];
            if (!playlist.tracks.some((item) => tkey(item) === tkey(track))) playlist.tracks.push(track);
            if (playlist.id === LIKED_PLAYLIST_ID
                    && !store.liked.some((item) => tkey(item) === tkey(track))) {
                store.liked.push(track);
            }
            await persistPlaylists();
            toast(`Dodano do „${playlist.name}”`);
        } catch (error) {
            toast(`Nie udało się dodać: ${errorText(error)}`, 'error');
        }
    }));
    nodes.push(sheetButton('+ Nowa playlista', async () => {
        const name = await promptText('Nowa playlista', 'Nazwa playlisty');
        if (name) await createPlaylist(name, track);
    }));
    openSheet('Dodaj do playlisty', nodes);
}

async function createPlaylist(name, firstTrack = null) {
    try {
        const playlist = await apiPost('/api/music/playlists', { name });
        playlist.tracks = playlist.tracks || [];
        if (firstTrack) {
            await json(`/api/music/playlists/${playlist.id}/tracks`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ track: firstTrack }),
            });
            playlist.tracks.push(firstTrack);
        }
        store.playlists.push(playlist);
        await persistPlaylists();
        toast(`Utworzono „${name}”`);
        if (ui.view === 'library') renderLibrary();
    } catch (error) {
        toast(`Nie udało się utworzyć playlisty: ${errorText(error)}`, 'error');
    }
}

/** Server-side track identity (`id|title`) — the client key (`tkey`) differs. */
function serverKey(track) {
    return `${track?.id || ''}|${track?.title || ''}`;
}

/**
 * Move one playlist track and persist the whole new order.
 * The UI is optimistic: a failure restores the server copy.
 */
async function reorderPlaylist(from, to) {
    const playlist = ui.activePlaylist;
    if (!playlist || playlist.read_only) return;
    const tracks = (playlist.tracks || []).slice();
    if (from < 0 || to < 0 || from >= tracks.length || to >= tracks.length) return;
    const [moved] = tracks.splice(from, 1);
    tracks.splice(to, 0, moved);
    playlist.tracks = tracks;
    renderPlaylistDetail();
    try {
        await fetch(`/api/music/playlists/${encodeURIComponent(playlist.id)}/order`, {
            method: 'PATCH',
            headers: {
                'Content-Type': 'application/json',
                ...(getToken() ? { Authorization: `Bearer ${getToken()}` } : {}),
            },
            body: JSON.stringify({ keys: tracks.map(serverKey) }),
        }).then((res) => {
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            return res.json();
        });
        const local = store.playlists.find((item) => item.id === playlist.id);
        if (local) local.tracks = tracks;
    } catch (error) {
        noteNetworkError();
        toast(`Nie udało się zapisać kolejności: ${errorText(error)}`, 'error');
        await refreshLibrary({ force: true }).catch(() => {});
    }
}

async function removeFromPlaylist(track) {
    const playlist = ui.activePlaylist;
    if (!playlist) return;
    try {
        await json(`/api/music/playlists/${playlist.id}/tracks`, {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ key: tkey(track) }),
        });
        playlist.tracks = (playlist.tracks || []).filter((item) => tkey(item) !== tkey(track));
        await persistPlaylists();
        renderPlaylistDetail();
    } catch (error) {
        toast(`Nie udało się usunąć utworu: ${errorText(error)}`, 'error');
    }
}

async function exportTrack(track) {
    const src = downloadSrc(track);
    if (!src) { toast('Nie ma skąd wyeksportować tego utworu', 'warning'); return; }
    toast('Przygotowuję plik…');
    try {
        const res = await apiFetch(src);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const name = exportName(track, res.headers.get('content-type') || blob.type);
        triggerDownload(URL.createObjectURL(blob), name);
        toast(`Zapisano „${name}” w plikach telefonu`);
    } catch (error) {
        noteNetworkError();
        toast(`Eksport nie powiódł się: ${errorText(error)}`, 'error');
    }
}

/** The whole playlist as a ZIP (audio + playlist.m3u8 + README) from the NAS. */
function exportPlaylistZip(playlist) {
    if (!playlist?.id) return;
    const url = withToken(`/api/music/export/zip?playlist_id=${encodeURIComponent(playlist.id)}`);
    triggerDownload(url, '');
    toast('Archiwum playlisty leci do plików telefonu');
}

function exportExtension(type) {
    const map = {
        'audio/mp4': 'm4a', 'audio/mpeg': 'mp3', 'audio/webm': 'webm',
        'audio/ogg': 'ogg', 'audio/aac': 'aac', 'audio/opus': 'opus',
    };
    return map[String(type || '').split(';')[0].trim().toLowerCase()] || 'm4a';
}

function exportName(track, type) {
    const base = `${track?.artist ? `${track.artist} - ` : ''}${track?.title || 'utwor'}`;
    const clean = base.replace(/[\\/:*?"<>|]+/g, ' ').replace(/\s{2,}/g, ' ').trim().slice(0, 120);
    return `${clean || 'utwor'}.${exportExtension(type)}`;
}

/** Anchor click → the browser saves the file in Downloads (user gesture kept). */
function triggerDownload(url, name) {
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = name || '';
    anchor.rel = 'noopener';
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    if (url.startsWith('blob:')) {
        setTimeout(() => { try { URL.revokeObjectURL(url); } catch { /* already gone */ } }, 60000);
    }
}

// ── "keep only the last N played episodes" (per subscription) ───────────────

function keepPlayedPrefs() {
    try { return JSON.parse(localStorage.getItem('ethos.music.keepPlayed') || '{}') || {}; } catch { return {}; }
}

function keepPlayed(podcastId) {
    if (!podcastId) return 0;
    const value = Number(keepPlayedPrefs()[podcastId]);
    return Number.isFinite(value) && value > 0 ? Math.min(50, value) : 0;
}

function setKeepPlayed(podcastId, count) {
    if (!podcastId) return 0;
    const next = Math.max(0, Math.min(50, Math.round(Number(count) || 0)));
    const map = keepPlayedPrefs();
    if (next > 0) map[podcastId] = next;
    else delete map[podcastId];
    try { localStorage.setItem('ethos.music.keepPlayed', JSON.stringify(map)); } catch { /* private mode */ }
    return next;
}

/**
 * After an episode ends: keep the newest N downloaded, unplayed episodes of that
 * subscription and delete the older ones (never pinned, never tracks).
 */
async function prunePlayedEpisodes(track) {
    const podcastId = track?.podcast_id || '';
    const keep = keepPlayed(podcastId);
    if (!podcastId || !keep) return 0;
    const rows = offline.downloadsSnapshot()
        .filter((row) => row.kind === 'episode' && row.status === 'done' && !row.pinned
            && (row.track?.podcast_id || '') === podcastId)
        .sort((a, b) => (Number(b.track?.date) || 0) - (Number(a.track?.date) || 0));
    const doomed = rows.slice(keep).map((row) => row.key);
    if (!doomed.length) return 0;
    const removed = await offline.deleteRows(doomed);
    if (removed) toast(`Usunięto ${removed} starszych odcinków (zostawiam ${keep})`);
    return removed;
}

async function downloadToNas(track) {
    try {
        await apiPost('/api/music/download', { video_id: track.id, url: track.file_url || '' });
        toast('Pobieranie na NAS rozpoczęte');
    } catch (error) {
        toast(`Pobieranie na NAS nie powiodło się: ${errorText(error)}`, 'error');
    }
}

/**
 * "Pobierz playlistę na NAS" — the engine downloads on the server (yt-dlp lives
 * there), the phone only watches `/api/music/downloads/progress`.
 */
async function downloadPlaylistToNas() {
    const playlist = ui.activePlaylist;
    if (!playlist) return;
    if (ui.net !== 'online') { toast('Pobieranie na NAS wymaga połączenia', 'warning'); return; }
    const ids = (playlist.tracks || [])
        .map((track) => String(track?.id || ''))
        .filter((id) => /^[A-Za-z0-9_-]{6,}$/.test(id))
        .slice(0, 100);
    if (!ids.length) {
        toast('Ta playlista nie ma utworów z YouTube, które można pobrać na NAS', 'warning');
        return;
    }
    // Inline strip on <body>: the desktop floating panel is disabled on the phone.
    let host = document.getElementById('mu-nas-task');
    if (!host) {
        host = document.createElement('div');
        host.id = 'mu-nas-task';
        host.className = 'mu-dl-task mu-nas-task';
        document.body.appendChild(host);
    }
    const task = startTask({
        appId: 'music',
        title: `NAS: ${playlist.name || 'playlista'}`,
        detail: 'Zlecanie pobierania…',
        total: ids.length,
        testIdPrefix: 'music-nas',
        host,
    });
    try {
        await apiPost('/api/music/download-batch', { video_ids: ids });
    } catch (error) {
        task.finish('failed', { detail: errorText(error) });
        setTimeout(() => host.remove(), 4000);
        notify({
            kind: 'error',
            title: 'Pobieranie na NAS',
            message: `${errorText(error)}. Silnik muzyczny instaluje się w Packages → Music Engine.`,
        });
        return;
    }
    pollNasBatch(task);
}

function pollNasBatch(task) {
    let stopped = false;
    const tick = async () => {
        if (stopped) return;
        try {
            const progress = await json('/api/music/downloads/progress');
            const total = Number(progress.total) || 0;
            const done = Number(progress.done) || 0;
            const failed = Number(progress.failed) || 0;
            const settled = done + failed;
            task.update({
                index: settled,
                total,
                percent: total ? Math.min(99, (settled / total) * 100) : null,
                detail: `${settled}/${total} · ${failed ? `${failed} błędów` : 'bez błędów'}`,
            });
            if (!progress.running && total > 0) {
                stopped = true;
                if (failed) task.finish('failed', { detail: `${done} gotowych, ${failed} nie udało się` });
                else task.finish('done', { wait: true, detail: `${done} plików w bibliotece NAS` });
                setTimeout(() => document.getElementById('mu-nas-task')?.remove(), 4000);
                toast(failed
                    ? `NAS: ${done} pobranych, ${failed} błędów`
                    : `NAS: ${done} utworów w bibliotece`, failed ? 'warning' : 'info');
                refreshLibrary({ force: true }).catch(() => {});
                return;
            }
        } catch (error) {
            stopped = true;
            task.finish('failed', { detail: errorText(error) });
            return;
        }
        setTimeout(tick, 1000);
    };
    setTimeout(tick, 900);
}

/** Save the current queue as a real playlist (create + one PUT per track). */
async function saveQueueAsPlaylist() {
    const tracks = (engine.queue || []).filter(Boolean);
    if (!tracks.length) { toast('Kolejka jest pusta', 'warning'); return; }
    const name = await promptText('Zapisz kolejkę jako playlistę', 'Nazwa playlisty');
    if (!name) return;
    try {
        const created = await apiPost('/api/music/playlists', { name });
        const id = created?.id;
        if (!id) throw new Error('Serwer nie zwrócił identyfikatora playlisty');
        for (const track of tracks.slice(0, 100)) {
            await json(`/api/music/playlists/${encodeURIComponent(id)}/tracks`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ track }),
            });
        }
        await refreshLibrary({ force: true });
        toast(`Zapisano „${name}” — ${tracks.length} utworów`);
    } catch (error) {
        noteNetworkError();
        toast(`Nie udało się zapisać kolejki: ${errorText(error)}`, 'error');
    }
}

/** `podcast:chapters` list for an episode; tapping a chapter seeks there. */
async function openChapters(track) {
    const url = track?.chapters_url;
    if (!url) return;
    try {
        const data = await json(`/api/music/chapters?url=${encodeURIComponent(url)}`);
        const list = (data.chapters || []).slice(0, 100);
        if (!list.length) { toast('Ten odcinek nie ma rozdziałów', 'warning'); return; }
        const nodes = list.map((chapter) => sheetButton(`${fmtDur(chapter.start)} · ${chapter.title}`, () => {
            engine.playQueue([track]);
            openPlayer();
            setTimeout(() => engine.seek(chapter.start), 500);
        }));
        openSheet('Rozdziały', nodes);
    } catch (error) {
        toast(`Nie udało się pobrać rozdziałów: ${errorText(error)}`, 'error');
    }
}

/** Episode "mark as listened": the resume position is the episode length. */
async function markEpisodePlayed(key) {
    const track = trackByKey(key) || offline.rowFor(key)?.track;
    if (!track) return;
    const duration = trackDuration(track);
    if (!duration) { toast('Nie znam długości odcinka', 'warning'); return; }
    await offline.savePosition(track, duration);
    toast('Oznaczono jako przesłuchane');
    if (ui.view === 'podcast') renderPodcastDetail();
}

/** Badge the episodes that are already listened to (position ≈ duration). */
async function decorateEpisodeRows(root) {
    const rows = [...root.querySelectorAll('.mu-row[data-ctx^="episode"]')];
    await Promise.all(rows.map(async (row) => {
        const track = trackByKey(row.dataset.key || '');
        const duration = trackDuration(track);
        if (!duration) return;
        const pos = await offline.loadPosition(track).catch(() => 0);
        if (pos < duration - 10) return;
        if (row.querySelector('[data-played-badge]')) return;
        const badge = document.createElement('span');
        badge.className = 'mu-row-badge';
        badge.dataset.playedBadge = '1';
        badge.textContent = 'przesłuchane';
        row.append(badge);
    }));
}

async function toggleLike(track) {
    const liked = store.liked.some((item) => tkey(item) === tkey(track));
    try {
        if (liked) {
            await json('/api/music/liked', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ key: tkey(track) }),
            });
            store.liked = store.liked.filter((item) => tkey(item) !== tkey(track));
        } else {
            await apiPost('/api/music/liked', { track });
            store.liked.push(track);
        }
        // Keep the local "Polubione" playlist in step so the offline mirror
        // downloads (or drops) the audio straight away.
        const playlist = likedPlaylist();
        if (playlist) {
            if (liked) playlist.tracks = playlist.tracks.filter((item) => tkey(item) !== tkey(track));
            else if (!playlist.tracks.some((item) => tkey(item) === tkey(track))) playlist.tracks.push(track);
            await persistPlaylists();
        }
        updatePlayer();
        if (ui.view === 'library' || ui.view === 'home') renderView();
    } catch (error) {
        toast(`Polubienia niezsynchronizowane: ${errorText(error)}`, 'warning');
    }
}

// ── player UI ──────────────────────────────────────────────────────────────

const FALLBACK_ART = '/static/icons/music-512.png';

function updateMini() {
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
    els.miniSub.textContent = track.artist || (isEpisode(track) ? 'Odcinek' : '');
    els.miniPlay.textContent = engine.isPlaying ? '❚❚' : '▶';
    if (els.miniPrev) els.miniPrev.disabled = engine.queue.length < 2;
    if (els.miniNext) els.miniNext.disabled = engine.queue.length < 2;
}

function paintLoopChips() {
    const loop = engine.abLoop;
    if (els.abA) els.abA.classList.toggle('active', !!loop);
    if (els.abB) {
        els.abB.classList.toggle('active', !!loop);
        els.abB.textContent = loop ? 'A–B ✕' : 'B';
    }
}

function updatePlayer() {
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
    els.playerSub.textContent = track.artist || (isEpisode(track) ? 'Odcinek podcastu' : '');
    els.playerLabel.textContent = track.is_live ? 'Radio na żywo' : isEpisode(track) ? 'Odcinek' : 'Odtwarzanie';
    els.live.hidden = !track.is_live;
    els.seek.disabled = !!track.is_live;
    els.like.classList.toggle('on', store.liked.some((item) => tkey(item) === tkey(track)));
    els.play.textContent = engine.isPlaying ? '❚❚' : '▶';
    els.shuffle.classList.toggle('on', engine.shuffle);
    els.shuffle.setAttribute('aria-pressed', String(engine.shuffle));
    els.repeat.classList.toggle('on', engine.repeat !== 'off');
    els.repeat.setAttribute('aria-pressed', String(engine.repeat !== 'off'));
    els.repeat.title = engine.repeat === 'off' ? 'Powtarzanie wyłączone'
        : engine.repeat === 'all' ? 'Powtarzaj wszystko' : 'Powtarzaj jeden utwór';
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

function updateQueueCount() {
    if (!els.queueCount) return;
    const count = engine.queue.length;
    els.queueCount.textContent = String(count);
    els.queueCount.hidden = count < 1;
}

function updateProgress({ pos = 0, dur = 0 }) {
    const track = engine.current;
    if (!track) return;
    const live = !!track.is_live;
    const ratio = !live && Number.isFinite(dur) && dur > 0 ? Math.min(1, pos / dur) : 0;
    if (!live && Number.isFinite(dur) && dur > 0) {
        els.seek.max = '1000';
        els.seek.value = String(Math.round(ratio * 1000));
        els.pos.textContent = fmtDur(pos);
        els.dur.textContent = fmtDur(dur);
        els.seek.setAttribute('aria-valuetext', `${fmtDur(pos)} z ${fmtDur(dur)}`);
    } else {
        els.seek.value = '0';
        els.pos.textContent = '0:00';
        els.dur.textContent = live ? 'na żywo' : '0:00';
    }
    // The mini player seeks with the same 0..1000 scale as the full player.
    if (els.miniSeek) {
        els.miniSeek.disabled = live;
        if (document.activeElement !== els.miniSeek) {
            els.miniSeek.value = String(Math.round(ratio * 1000));
        }
        els.miniSeek.setAttribute('aria-valuetext', live ? 'na żywo'
            : `${fmtDur(pos)} z ${fmtDur(dur || 0)}`);
    }
    els.play.textContent = engine.isPlaying ? '❚❚' : '▶';
    els.miniPlay.textContent = engine.isPlaying ? '❚❚' : '▶';
}

function updateSleepHint() {
    const mode = engine.sleepMode;
    if (mode === 'tracks') {
        els.sleepHint.hidden = false;
        els.sleepHint.textContent = `Wyłącznik czasowy: po ${engine.sleepTracks} utworach`;
        els.sleep.classList.add('on');
        return;
    }
    if (mode === 'end-of-track') {
        els.sleepHint.hidden = false;
        els.sleepHint.textContent = 'Wyłącznik czasowy: koniec utworu';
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
    els.sleepHint.textContent = `Wyłącznik czasowy: ${left} min`;
    els.sleep.classList.add('on');
}

function renderQueue() {
    const rows = (track, index) => `
        <div class="mu-row${index === engine.index ? ' playing' : ''}" data-act="queue-jump" data-index="${index}" role="button" tabindex="0">
            <span class="mu-row-art" aria-hidden="true"></span>
            <div class="mu-row-main">
                <div class="mu-row-title">${esc(track.title || '')}</div>
                <div class="mu-row-sub">${esc(track.artist || '')}${offline.hasLocal(track) ? ' · offline' : ''}</div>
            </div>
            ${index > 0 ? `<button type="button" class="mu-row-more" data-act="queue-up" data-index="${index}" aria-label="Przesuń w górę">↑</button>` : ''}
            ${index < engine.queue.length - 1 ? `<button type="button" class="mu-row-more" data-act="queue-down" data-index="${index}" aria-label="Przesuń w dół">↓</button>` : ''}
            <button type="button" class="mu-row-more" data-act="queue-remove" data-index="${index}" aria-label="Usuń z kolejki">✕</button>
        </div>`;
    // The queue can be a whole 2 000-track playlist — append it in chunks too.
    htmlList(els.queueList, engine.queue, rows, 'Kolejka jest pusta.');
    updateQueueCount();
}

function openPlayer() {
    if (!engine.current) return;
    renderQueue();
    els.player.hidden = false;
    els.player.style.transform = '';
    updatePlayer();
}

function closePlayer() {
    els.player.hidden = true;
    els.queue.hidden = true;
    els.player.style.transform = '';
}

/** Sleep timer: presets, "end of track" and a custom number of minutes. */
function openSleepSheet() {
    const options = [15, 30, 45, 60, 90];
    const nodes = options.map((minutes) => sheetButton(`${minutes} min`, () => {
        engine.setSleepTimer(minutes);
        updateSleepHint();
        toast(`Wyłącznik: ${minutes} min`);
    }));
    nodes.push(sheetButton('Koniec utworu', () => {
        engine.setSleepTimer('end-of-track');
        updateSleepHint();
        toast('Wyłącznik: po tym utworze');
    }));
    nodes.push(sheetButton('Własna wartość', async () => {
        const value = await promptText('Wyłącznik czasowy', 'Minuty (5–120)');
        const minutes = Math.max(5, Math.min(120, Number(value) || 0));
        if (!minutes) return;
        engine.setSleepTimer(minutes);
        updateSleepHint();
        toast(`Wyłącznik: ${minutes} min`);
    }));
    nodes.push(sheetButton(engine.sleepMode === 'off' ? 'Wyłącznik wyłączony' : 'Wyłącz', () => {
        engine.setSleepTimer(0);
        updateSleepHint();
        toast('Wyłącznik wyłączony');
    }));
    nodes.push(sheetButton('Po N utworach', async () => {
        const value = await promptText('Wyłącznik: po ilu utworach?', 'Liczba utworów (1–10)');
        const count = Math.max(1, Math.min(10, Number(value) || 0));
        if (!count) return;
        engine.setSleepTimer(0);
        engine.setSleepTracks(count);
        updateSleepHint();
        toast(`Wyłącznik: po ${count} utworach`);
    }));
    openSheet('Wyłącznik czasowy', nodes);
}

/**
 * A streamed (not downloaded) track costs a yt-dlp resolve on the NAS, which is
 * where the 2–10 s "nothing happens" gap comes from. Resolve the next couple of
 * queue entries in the background so the NAS has the URL cached by the time the
 * user gets there (the backend keeps resolved URLs for 30 min).
 */
function warmUpcomingTracks() {
    const queue = engine.queue || [];
    for (let i = engine.index + 1; i < Math.min(queue.length, engine.index + 3); i += 1) {
        const track = queue[i];
        if (!track || !track.id || track.is_live || isEpisode(track)) continue;
        if (offline.hasLocal(track) || ui.warmed.has(track.id)) continue;
        ui.warmed.add(track.id);
        if (ui.warmed.size > 50) ui.warmed = new Set([...ui.warmed].slice(-25));
        json(`/api/music/resolve?video_id=${encodeURIComponent(track.id)}`).catch(() => {});
    }
}

function playbackKeys() {
    const keys = [];
    if (engine.current) keys.push(tkey(engine.current));
    (engine.queue || []).forEach((track) => { keys.push(tkey(track)); });
    return keys;
}

function wireEngine() {
    if (ui.engineWired) return;
    ui.engineWired = true;
    engine.on('track', () => {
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
    engine.on('playing', () => { updatePlayer(); updateMini(); });
    engine.on('time', (data) => updateProgress(data || {}));
    engine.on('queue', () => { renderQueue(); offline.prioritise(playbackKeys()); warmUpcomingTracks(); });
    engine.on('mode', () => updatePlayer());
    engine.on('sleep', () => { updateSleepHint(); updatePlayer(); });
    engine.on('skip-missing', ({ count = 0 } = {}) => {
        notify({
            kind: 'warning',
            title: 'Gra tylko z urządzenia',
            message: `Pominięto ${count} ${count === 1 ? 'utwór' : 'utworów'}, których nie ma na telefonie.`,
        });
    });
    engine.on('error', ({ track } = {}) => {
        noteNetworkError();
        notify({
            kind: 'error',
            title: 'Odtwarzanie',
            message: `Nie udało się odtworzyć „${track?.title || 'utworu'}”. Sprawdź połączenie i spróbuj ponownie.`,
        });
    });
}

/** Home's "Ostatnio odtwarzane" stays useful offline: mirror the play locally. */
function mirrorHistory(track) {
    const key = tkey(track);
    bumpPlays(track);
    const at = ui.historySent.get(key) || 0;
    if (Date.now() - at < 30000) return;
    ui.historySent.set(key, Date.now());
    store.history = [track, ...store.history.filter((item) => tkey(item) !== key)].slice(0, 50);
    if (ui.view === 'home' || ui.view === 'library') renderView();
}

/** Play counter for "Najczęściej grane" (device-local, capped at 1000 keys). */
function bumpPlays(track) {
    const key = tkey(track);
    if (!key) return;
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.plays') || '{}') || {};
        map[key] = (Number(map[key]) || 0) + 1;
        const entries = Object.entries(map).slice(-1000);
        localStorage.setItem('ethos.music.plays', JSON.stringify(Object.fromEntries(entries)));
    } catch { /* private mode */ }
}

function playsMap() {
    try { return JSON.parse(localStorage.getItem('ethos.music.plays') || '{}') || {}; } catch { return {}; }
}

/** Top tracks by play count, resolved against everything we know about tracks. */
function mostPlayed(limit = 8) {
    const counts = playsMap();
    return Object.entries(counts)
        .map(([key, count]) => ({ track: trackByKey(key), count: Number(count) || 0 }))
        .filter((entry) => entry.track && entry.count > 0)
        .sort((a, b) => b.count - a.count)
        .slice(0, limit);
}

function wirePublicUi() {
    if (ui.wired) return;
    ui.wired = true;
    bindSwipeRows(els.content);
    bindSwipeRows(els.queueList);
    // nav
    els.nav.addEventListener('click', (event) => {
        const button = event.target.closest('[data-view]');
        if (!button) return;
        if (ui.localOnly && !['downloads', 'settings'].includes(button.dataset.view)) {
            toast('Offline — dostępne są pobrane utwory.', 'info');
            return;
        }
        go(button.dataset.view);
    });
    // content actions
    els.content.addEventListener('click', onContentClick);
    // Two views filter in place: rebuilding them on every keystroke would steal
    // the caret and (for downloads) restart the row repaint loop.
    els.content.addEventListener('input', (event) => {
        if (event.target.id === 'mu-dl-search') { ui.dlQuery = event.target.value.trim(); paintDownloadList(); return; }
        if (event.target.id === 'mu-pl-search') { ui.plQuery = event.target.value; paintPlaylistTracks(); return; }
        if (event.target.id === 'mu-server-search') { ui.server.query = event.target.value.trim(); paintServerList(); }
    });
    els.content.addEventListener('change', (event) => {
        if (event.target.id === 'mu-dl-sort') { ui.dlSort = event.target.value; paintDownloadList(); }
    });
    els.content.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            const target = event.target.closest('[data-act]');
            if (target) { event.preventDefault(); onContentClick(event); }
        }
    });
    // menu
    els.menuBtn.addEventListener('click', () => {
        const open = els.menu.hidden;
        els.menu.hidden = !open;
        els.menuBtn.setAttribute('aria-expanded', String(open));
    });
    els.menu.addEventListener('click', (event) => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        els.menu.hidden = true;
        els.menuBtn.setAttribute('aria-expanded', 'false');
        if (action === 'downloads') go('downloads');
        else if (action === 'maintenance') go('maintenance');
        else if (action === 'diagnostics') go('diagnostics');
        else if (action === 'theme') cycleTheme();
        else if (action === 'about') openAbout();
        else if (action === 'logout') logout();
    });
    // mini player
    els.mini.addEventListener('click', (event) => {
        if (event.target.closest('button, input')) return;
        openPlayer();
    });
    els.miniPlay.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.toggle();
        updateMini();
    });
    els.miniPrev?.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.prev();
    });
    els.miniNext?.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.next();
    });
    els.miniSeek?.addEventListener('input', () => {
        const dur = engine.audio.duration || 0;
        if (dur) engine.seek((Number(els.miniSeek.value) / 1000) * dur);
    });
    // swipe up on the mini player opens it; swipe down closes the player
    bindSwipe(els.mini, { onUp: openPlayer });
    bindSwipe(els.player, { onDown: closePlayer, ignore: '#mu-queue, .mu-sheet, input' });
    // full player
    $('mu-player-close').addEventListener('click', closePlayer);
    els.play.addEventListener('click', () => { engine.toggle(); updatePlayer(); });
    $('mu-prev').addEventListener('click', () => engine.prev());
    $('mu-next').addEventListener('click', () => engine.next());
    els.shuffle.addEventListener('click', () => { engine.toggleShuffle(); updatePlayer(); });
    els.repeat.addEventListener('click', () => { engine.cycleRepeat(); updatePlayer(); });
    els.like.addEventListener('click', () => { if (engine.current) toggleLike(engine.current); });
    els.sleep.addEventListener('click', openSleepSheet);
    els.rate?.addEventListener('click', cycleRate);
    els.skipBack?.addEventListener('click', () => {
        engine.seek(Math.max(0, (engine.audio.currentTime || 0) - SKIP_BACK_S));
    });
    els.skipFwd?.addEventListener('click', () => {
        engine.seek((engine.audio.currentTime || 0) + SKIP_FWD_S);
    });
    els.abA?.addEventListener('click', () => {
        ui.markerA = engine.audio.currentTime || 0;
        toast(`Punkt A: ${fmtDur(ui.markerA)}`);
        paintLoopChips();
    });
    els.abB?.addEventListener('click', () => {
        if (engine.abLoop) {
            engine.clearLoop();
            ui.markerA = null;
            toast('Zapętlenie A–B wyłączone');
            paintLoopChips();
            return;
        }
        const end = engine.audio.currentTime || 0;
        if (ui.markerA == null) { toast('Najpierw ustaw punkt A', 'warning'); return; }
        if (end <= ui.markerA + 1) { toast('Punkt B musi być później niż A', 'warning'); return; }
        engine.setLoop(ui.markerA, end);
        toast(`Zapętlam ${fmtDur(ui.markerA)}–${fmtDur(end)}`);
        paintLoopChips();
    });
    els.seek.addEventListener('input', () => {
        const dur = engine.audio.duration || 0;
        if (dur) engine.seek((Number(els.seek.value) / 1000) * dur);
    });
    $('mu-queue-btn').addEventListener('click', () => {
        els.queue.hidden = !els.queue.hidden;
        if (!els.queue.hidden) renderQueue();
    });
    $('mu-queue-close').addEventListener('click', () => { els.queue.hidden = true; });
    $('mu-queue-save')?.addEventListener('click', saveQueueAsPlaylist);
    $('mu-queue-clear')?.addEventListener('click', () => {
        engine.clearQueue();
        renderQueue();
        closePlayer();
    });
    els.queueList.addEventListener('click', (event) => {
        const remove = event.target.closest('[data-act="queue-remove"]');
        if (remove) {
            event.stopPropagation();
            engine.removeAt(Number(remove.dataset.index));
            renderQueue();
            return;
        }
        const up = event.target.closest('[data-act="queue-up"]');
        if (up) {
            event.stopPropagation();
            const index = Number(up.dataset.index);
            engine.moveAt(index, index - 1);
            renderQueue();
            return;
        }
        const down = event.target.closest('[data-act="queue-down"]');
        if (down) {
            event.stopPropagation();
            const index = Number(down.dataset.index);
            engine.moveAt(index, index + 1);
            renderQueue();
            return;
        }
        const row = event.target.closest('[data-index]');
        if (row) { engine.jumpTo(Number(row.dataset.index)); renderQueue(); }
    });
    // sheet
    els.sheet.addEventListener('click', (event) => {
        if (event.target.closest('[data-close="sheet"]')) closeSheet();
    });
    // login / online / install / theme
    els.loginForm.addEventListener('submit', login);
    window.addEventListener('online', () => {
        setNetState('online');
        if (ui.localOnly) { location.reload(); return; }
        offline.resumeServerErrors();
        loadState().then(renderView);
    });
    window.addEventListener('offline', () => setNetState('offline'));
    window.addEventListener('popstate', () => {
        if (ui.view === 'playlist') go('library');
        else if (ui.view === 'podcast') go('podcasts');
        else closePlayer();
    });
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
            offline.resumeServerErrors();
            if (!ui.localOnly) { refreshLibrary(); probeNet().catch(() => {}); }
        }
    });
    window.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        if (!els.player.hidden) { closePlayer(); return; }
        if (!els.sheet.hidden) closeSheet();
    });
    if (window.matchMedia) {
        try {
            window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
                if (themePref() === 'auto') applyTheme('auto');
            });
        } catch { /* older engine */ }
    }
    window.addEventListener('beforeinstallprompt', (event) => {
        event.preventDefault();
        ui.installPrompt = event;
        els.install.hidden = false;
    });
    els.install.addEventListener('click', async () => {
        if (!ui.installPrompt) return;
        ui.installPrompt.prompt();
        try { await ui.installPrompt.userChoice; } catch { /* ignore */ }
        ui.installPrompt = null;
        els.install.hidden = true;
    });
    if ('serviceWorker' in navigator && window.isSecureContext) {
        navigator.serviceWorker.register('/sw.js').catch((error) => logWarn('SW registration failed', String(error)));
    }
    if (window.matchMedia('(display-mode: standalone)').matches) els.install.hidden = true;
}

function toggleTheme() {
    cycleTheme();
}

/**
 * Horizontal row gestures: swipe right likes, swipe left opens the action strip
 * (like / queue / the list-specific action). The Android back gesture starts at
 * the very edge, so gestures beginning within 24 px of either side are ignored,
 * vertical movement is left to the scroller and the click after a swipe is
 * swallowed so a swipe never starts playback.
 */
function bindSwipeRows(root) {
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

/** Repaint every strip heart for a key (a gesture and a tap both land here). */
function paintSwipeHearts(key) {
    const liked = store.liked.some((item) => tkey(item) === key);
    document.querySelectorAll('[data-act="swipe-like"]').forEach((button) => {
        if (button.dataset.key !== key) return;
        button.textContent = liked ? '♥' : '♡';
        button.classList.toggle('on', liked);
        button.setAttribute('aria-pressed', String(liked));
    });
}

/** Swipe actions need the same behaviour as the row menu, without the sheet. */
async function swipeAction(act, key) {
    const track = trackByKey(key);
    if (!track) return;
    if (act === 'swipe-like') {
        await toggleLike(track);
        paintSwipeHearts(key);
        return;
    }
    if (act === 'swipe-queue') {
        engine.addToQueue(track);
        toast('Dodano do kolejki');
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
            toast(`Nie udało się usunąć z playlisty: ${errorText(error)}`, 'error');
            return;
        }
        playlist.tracks = (playlist.tracks || []).filter((item) => tkey(item) !== key);
        toast('Usunięto z playlisty');
        renderView();
        return;
    }
    if (act === 'swipe-device') {
        offline.downloadTrack(track);
        toast('Pobieranie na to urządzenie…');
        return;
    }
    if (act === 'swipe-played') {
        await markEpisodePlayed(key);
    }
}

/** Swipe gestures: vertical only (mobile OS owns horizontal back/forward). */
function bindSwipe(el, { onUp = null, onDown = null, ignore = '' } = {}) {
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

/** "O aplikacji": what this page is, where it works offline, install hint. */
function openAbout() {
    const stats = offline.stats();
    const node = (text) => {
        const p = document.createElement('p');
        p.className = 'mu-muted';
        p.textContent = text;
        return p;
    };
    const nodes = [
        node(`EthOS Music PWA — ${location.host}`),
        node(`Na tym urządzeniu: ${stats.count} utworów · ${fmtBytes(stats.bytes)}`),
        node('Telefon korzysta z tego samego konta i biblioteki co aplikacja na komputerze. '
            + 'Odtwarzanie w tle działa przez Media Session, a bez sieci grają pobrane playlisty i odcinki.'),
    ];
    if (ui.installPrompt) {
        nodes.push(sheetButton('Zainstaluj aplikację', () => els.install.click()));
    }
    openSheet('O aplikacji', nodes);
}

// ── content click handling ─────────────────────────────────────────────────

async function onContentClick(event) {
    const target = event.target.closest('[data-act]');
    if (!target) return;
    const act = target.dataset.act;
    const key = target.dataset.key || '';
    // ── shell / offline-first controls ────────────────────────────────────
    if (act === 'probe-net') {
        const state = await probeNet();
        if (ui.view !== 'login') renderView();
        toast(state === 'online' ? 'NAS odpowiada' : 'NAS nadal nie odpowiada', state === 'online' ? 'info' : 'warning');
        return;
    }
    if (act === 'retry-view') {
        if (ui.view === 'search' && ui.searchState?.query) runSearch(ui.searchState.query, { record: false });
        else if (ui.libTab === 'server' && ui.view === 'library') loadServerLibrary({ reset: true }).catch(() => {});
        else renderView();
        return;
    }
    if (act === 'search-filter') { ui.searchFilter = target.dataset.filter || 'all'; paintSearchResults(); return; }
    if (act === 'toggle-offline-only') {
        engine.setOfflineOnly(!engine.offlineOnly);
        toast(engine.offlineOnly ? 'Kolejka gra tylko z urządzenia' : 'Kolejka może używać sieci');
        renderDownloads();
        return;
    }
    if (act === 'lib-tab') { ui.libTab = target.dataset.tab === 'server' ? 'server' : 'playlists'; paintLibrary(); return; }
    if (act === 'refresh-library') {
        await refreshLibrary({ force: true });
        toast(ui.net === 'online' ? 'Biblioteka odświeżona' : 'Bez połączenia — zostaje ostatnia kopia');
        return;
    }
    if (act === 'server-reload') { await loadServerLibrary({ reset: true }); return; }
    if (act === 'server-shrink') {
        // Convert heavy NAS files to 96 kbps AAC (server side, one at a time).
        try {
            await apiPost('/api/music/library/optimize', { threshold_mb: 8, bitrate: 96 });
            toast('Optymalizacja biblioteki NAS rozpoczęta');
        } catch (error) {
            toast(error?.status === 409
                ? 'Optymalizacja już trwa'
                : `Nie udało się zlecić optymalizacji: ${errorText(error)}`, 'warning');
            return;
        }
        const poll = async () => {
            let state = null;
            try { state = await json('/api/music/library/optimize'); } catch { return; }
            if (!state) return;
            if (state.running) { setTimeout(poll, 2000); return; }
            if (state.total) {
                toast(`Biblioteka mniejsza o ${fmtBytes(state.saved || 0)} (${state.done} plików)`, 'success');
                loadServerLibrary({ reset: true }).catch(() => {});
            } else {
                toast('Brak plików powyżej progu — biblioteka jest już lekka');
            }
        };
        setTimeout(poll, 2000);
        return;
    }
    if (act === 'server-more') { await loadServerLibrary(); return; }
    if (act === 'server-play-artist') {
        const artist = target.dataset.artist || '';
        const tracks = serverTracks().filter((track) => (track.artist || 'Bez wykonawcy') === artist);
        if (!tracks.length) return;
        setQueueContext(tracks);
        engine.playQueue(tracks, 0);
        openPlayer();
        return;
    }
    if (act === 'batch-to-nas') { downloadPlaylistToNas(); return; }
    if (act === 'rename-playlist') {
        const playlist = ui.activePlaylist;
        if (!playlist) return;
        const name = await promptText('Zmień nazwę playlisty', playlist.name || 'Nazwa');
        if (!name || name === playlist.name) return;
        try {
            await json(`/api/music/playlists/${encodeURIComponent(playlist.id)}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name }),
            });
            playlist.name = name;
            const local = store.playlists.find((item) => item.id === playlist.id);
            if (local) local.name = name;
            toast('Nazwa zmieniona');
            renderPlaylistDetail();
        } catch (error) {
            toast(`Nie udało się zmienić nazwy: ${errorText(error)}`, 'error');
        }
        return;
    }
    if (act === 'import-m3u') {
        const playlist = ui.activePlaylist;
        if (!playlist) return;
        const area = document.createElement('textarea');
        area.className = 'mu-sheet-input';
        area.rows = 8;
        area.placeholder = '#EXTM3U…';
        const submit = document.createElement('button');
        submit.type = 'button';
        submit.className = 'mu-btn primary';
        submit.textContent = 'Importuj';
        submit.addEventListener('click', async () => {
            const content = area.value.trim();
            if (!content) { toast('Wklej listę M3U', 'warning'); return; }
            try {
                const result = await json(`/api/music/playlists/${encodeURIComponent(playlist.id)}/import-m3u`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ content }),
                });
                closeSheet();
                await refreshLibrary({ force: true });
                const missing = (result.unmatched || []).length;
                toast(`Dodano ${result.added}${missing ? `, nie znaleziono ${missing}` : ''}`, missing ? 'warning' : 'info');
                if (ui.view === 'playlist') renderPlaylistDetail();
            } catch (error) {
                toast(`Import nie powiódł się: ${errorText(error)}`, 'error');
            }
        });
        openSheet('Import listy M3U', [area, submit]);
        return;
    }
    if (act === 'export-playlist') { exportPlaylistZip(ui.activePlaylist); return; }
    if (act === 'episode-played') { await markEpisodePlayed(key); return; }
    if (act === 'open-maintenance') { go('maintenance'); return; }
    if (act === 'copy-diagnostics') {
        try {
            await navigator.clipboard.writeText(ui.diagReport || '');
            toast('Raport skopiowany do schowka');
        } catch { toast('Nie mogę skopiować — zaznacz tekst ręcznie', 'warning'); }
        return;
    }
    if (act === 'verify-downloads') {
        // Refresh the NAS index first: a missing file should come back from the
        // server copies, not from YouTube (the index is cached for a minute).
        const nasCount = await loadNasIndex({ force: true });
        const verify = await offline.verifyAll();
        ui.verify = { at: Date.now(), ...verify };
        const fromNas = nasCount > 0 && verify.missing > 0;
        toast(verify.missing
            ? `Sprawdzono ${verify.checked} plików — ${verify.missing} odtwarzam${fromNas ? ' (najpierw z NAS)' : ''}`
            : `Sprawdzone: ${verify.checked} plików, wszystko na miejscu`, verify.missing ? 'warning' : 'info');
        if (ui.view === 'settings' || ui.view === 'maintenance') renderView();
        return;
    }
    if (act === 'nas-restore') {
        // Restore the device from the NAS copies: no YouTube traffic at all.
        await loadNasIndex({ force: true });
        offline.acknowledgeMirror();
        offline.acknowledgeLost();
        offline.setAutoDownload(true);
        await offline.syncPlaylists(store.playlists);
        toast('Odtwarzam pobrane z NAS — pliki kopiują się z serwera');
        reportDeviceCount().catch(() => {});
        renderView();
        return;
    }
    if (act === 'lost-again') {
        offline.acknowledgeMirror();
        offline.acknowledgeLost();
        offline.setAutoDownload(true);
        await offline.syncPlaylists(store.playlists);
        toast('Pobieram playlisty od nowa');
        reportDeviceCount().catch(() => {});
        renderView();
        return;
    }
    if (act === 'mirror-off') {
        offline.setAutoDownload(false);
        offline.acknowledgeLost();
        toast('Automatyczne pobieranie wyłączone — włącz je w Ustawieniach');
        renderView();
        return;
    }
    if (act === 'persist-request') {
        const ok = await offline.requestPersist();
        localStorage.setItem('ethos.music.persistNotice', '1');
        toast(ok
            ? 'Trwałe przechowywanie włączone — system nie usunie pobranych plików'
            : 'Przeglądarka nie zgodziła się jeszcze — spróbuj po dodaniu aplikacji do ekranu głównego',
        ok ? 'success' : 'warning');
        renderView();
        return;
    }
    if (act === 'dismiss-persist-notice') {
        try { localStorage.setItem('ethos.music.persistNotice', '1'); } catch { /* private mode */ }
        renderView();
        return;
    }
    if (act === 'orphan-keep') {
        await offline.pinRow(key);
        toast('Zostanie na telefonie na stałe');
        renderMaintenance();
        return;
    }
    if (act === 'orphan-delete') {
        await offline.deleteRows([key]);
        toast('Usunięto z urządzenia');
        renderMaintenance();
        return;
    }
    if (act === 'orphans-clear') {
        const count = offline.orphans().length;
        openSheet(`Usunąć ${count} utworów?`, [
            sheetButton('Tak, usuń i zwolnij miejsce', async () => {
                const removed = await offline.deleteRows(offline.orphans().map((row) => row.key));
                toast(`Usunięto ${removed} utworów`);
                renderMaintenance();
            }),
            sheetButton('Anuluj', () => {}),
        ]);
        return;
    }
    if (act === 'play-track') { playTrackByKey(key); return; }
    if (act.startsWith('swipe-')) { swipeAction(act, key); return; }
    if (act === 'track-menu') { openRowMenu(trackByKey(key), target.dataset.ctx || 'search'); return; }
    if (act === 'go') { go(target.dataset.view); return; }
    if (act === 'category') {
        const category = CATEGORIES[Number(target.dataset.index)];
        if (category) { const input = $('mu-search-input'); if (input) input.value = category.query; runSearch(category.query); }
        return;
    }
    if (act === 'history') { runSearch(target.dataset.query); return; }
    if (act === 'more-tracks') { if (ui.searchState) runSearch(ui.searchState.query, { append: true }); return; }
    if (act === 'suggest') {
        const type = target.dataset.type;
        if (type === 'playlist') { openPlaylistById(target.dataset.id); return; }
        if (type === 'podcast') { openPodcast(target.dataset.id); return; }
        const query = target.dataset.title || '';
        runSearch(query);
        return;
    }
    if (act === 'open-podcast') { openPodcast(target.dataset.id); return; }
    if (act === 'add-feed') { addCustomFeed(); return; }
    if (act === 'podcast-refresh') {
        const pod = ui.activePodcast;
        if (!pod) return;
        if (ui.net !== 'online') { toast('Odświeżenie odcinków wymaga połączenia', 'warning'); return; }
        ui.podcastFailedId = null;
        refreshPodcast(pod, (store.podcasts.subscribed || []).find((item) => item.id === pod.id));
        return;
    }
    if (act === 'podcast-auto') {
        const id = target.dataset.id || ui.activePodcast?.id || '';
        if (!id) return;
        const on = !isPodcastAuto(id);
        setPodcastAuto(id, on);
        if (on) {
            const queued = syncPodcastDownloads(id, store.podcasts.episodes?.[id] || []);
            if (!queued) toast('Najnowsze odcinki są już na urządzeniu');
        } else {
            toast('Automatyczne pobieranie nowych odcinków wyłączone');
        }
        if (ui.view === 'podcast') renderPodcastDetail();
        return;
    }
    if (act === 'podcast-rate') {
        const id = target.dataset.id || '';
        if (!id) return;
        const current = podcastRate(id) || ratePrefs().episode;
        const at = RATE_STEPS.findIndex((step) => Math.abs(step - current) < 0.001);
        const next = RATE_STEPS[(at + 1) % RATE_STEPS.length];
        setPodcastRate(id, next);
        if (engine.current && isEpisode(engine.current) && (engine.current.podcast_id || '') === id) {
            engine.setRate(next);
            paintRateChip();
        }
        toast(`Ten podcast: ${String(next).replace('.', ',')}×`);
        if (ui.view === 'podcast') renderPodcastDetail();
        return;
    }
    if (act === 'podcast-intro') {
        const id = target.dataset.id || '';
        if (!id) return;
        const value = await promptText('Pomiń intro', 'Sekundy (0 = nie pomijaj, maks. 300)');
        const seconds = setIntroSkip(id, value);
        toast(seconds ? `Intro pomijane: ${seconds} s` : 'Pomijanie intra wyłączone');
        if (ui.view === 'podcast') renderPodcastDetail();
        return;
    }
    if (act === 'podcast-keep') {
        const id = target.dataset.id || '';
        if (!id) return;
        const value = await promptText(
            'Ile przesłuchanych odcinków zostawiać?',
            '0 = wszystkie, maks. 50',
        );
        const keep = setKeepPlayed(id, value);
        if (!keep) {
            toast('Wszystkie pobrane odcinki zostają');
        } else {
            await prunePlayedEpisodes({ podcast_id: id });
            toast(`Po odsłuchaniu zostaną ${keep} najnowsze odcinki`);
        }
        if (ui.view === 'podcast') renderPodcastDetail();
        return;
    }
    if (act === 'podcast-unsubscribe') {
        try {
            await json(`/api/music/podcasts/${target.dataset.id}`, { method: 'DELETE' });
            store.podcasts.subscribed = (store.podcasts.subscribed || []).filter((item) => item.id !== target.dataset.id);
            toast('Subskrypcja usunięta');
            go('podcasts');
        } catch (error) { toast(errorText(error), 'error'); }
        return;
    }
    if (act === 'play-station') { playStation(stationById(target.dataset.station)); return; }
    if (act === 'station-fav') { toggleFavourite(target.dataset.station); return; }
    if (act === 'open-playlist') { openPlaylistById(target.dataset.id); return; }
    if (act === 'open-shared') { openSharedPlaylist(target.dataset.id); return; }
    if (act === 'new-playlist') { const name = await promptText('Nowa playlista', 'Nazwa playlisty'); if (name) await createPlaylist(name); return; }
    if (act === 'play-playlist') { if (ui.activePlaylist?.tracks?.length) { engine.playQueue(ui.activePlaylist.tracks); openPlayer(); } return; }
    if (act === 'shuffle-playlist') {
        const tracks = ui.activePlaylist?.tracks || [];
        if (tracks.length) {
            const shuffled = tracks.slice().sort(() => Math.random() - 0.5);
            engine.playQueue(shuffled);
            openPlayer();
        }
        return;
    }
    if (act === 'download-playlist') {
        const tracks = ui.activePlaylist?.tracks || [];
        const queued = offline.downloadPlaylist(tracks);
        toast(queued ? `${queued} utworów w kolejce pobierania` : 'Wszystko z tej playlisty jest już na urządzeniu');
        return;
    }
    if (act === 'delete-playlist') {
        const playlist = ui.activePlaylist;
        if (!playlist) return;
        openSheet('Usunąć playlistę?', [
            sheetButton(playlist.id === LIKED_PLAYLIST_ID ? 'Tak, wyczyść' : 'Tak, usuń', async () => {
                try {
                    await json(`/api/music/playlists/${playlist.id}`, { method: 'DELETE' });
                    store.playlists = store.playlists.filter((item) => item.id !== playlist.id);
                    if (playlist.id === LIKED_PLAYLIST_ID) store.liked = [];
                    await persistPlaylists();
                    toast(playlist.id === LIKED_PLAYLIST_ID ? 'Polubienia wyczyszczone' : 'Playlista usunięta');
                    go('library');
                } catch (error) { toast(errorText(error), 'error'); }
            }),
            sheetButton('Anuluj', () => {}),
        ]);
        return;
    }
    if (act === 'play-download' || act === 'download-menu') {
        const row = offline.rowFor(key);
        if (act === 'download-menu') { openDownloadMenu(key); return; }
        if (row?.status === 'done') { engine.playQueue([row.track]); openPlayer(); return; }
        const percent = row ? rowPercent(row) : null;
        toast(row && row.status !== 'queued'
            ? `Pobieranie: ${percent == null ? 'w toku' : `${percent}%`} — otwórz ⋮, aby wstrzymać`
            : 'Utwór nie jest jeszcze pobrany', 'warning');
        return;
    }
    if (act === 'dl-filter') { ui.dlFilter = target.dataset.filter || 'all'; renderDownloads(); return; }
    if (act === 'play-downloads') {
        const tracks = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track).map((row) => row.track);
        if (!tracks.length) { toast('Brak pobranych utworów', 'warning'); return; }
        setQueueContext(tracks);
        engine.playQueue(tracks);
        openPlayer();
        return;
    }
    if (act === 'pause-downloads') { await offline.pauseDownloads('manual'); renderDownloads(); toast('Pobieranie wstrzymane'); return; }
    if (act === 'retry-failed') {
        const count = offline.retryAllFailed();
        toast(count ? `Ponawiam ${count} pobrań` : 'Nic do ponowienia');
        return;
    }
    if (act === 'resume-downloads') { await offline.resumeDownloads(); renderDownloads(); toast('Wznowiono pobieranie'); return; }
    if (act === 'open-downloads') { go('downloads'); return; }
    if (act === 'clear-downloads') {
        openSheet('Wyczyścić pobrane?', [
            sheetButton('Tak, usuń wszystko', async () => {
                await offline.clearAll();
                toast('Pobrane usunięte');
                renderSettings();
            }),
            sheetButton('Anuluj', () => {}),
        ]);
        return;
    }
    if (act === 'toggle-theme') { toggleTheme(); return; }
    if (act === 'install-app') {
        if (ui.installPrompt) els.install.click();
        else toast('Użyj menu przeglądarki → „Dodaj do ekranu głównego”', 'info');
        return;
    }
    if (act === 'logout') { logout(); return; }
    if (act === 'back') {
        if (ui.view === 'maintenance' || ui.view === 'diagnostics') go('settings');
        else if (ui.view === 'playlist') go('library');
        else if (ui.view === 'podcast') go('podcasts');
        else go('home');
        return;
    }
    if (act === 'queue-jump') { engine.jumpTo(Number(target.dataset.index)); renderQueue(); }
}

function playTrackByKey(key) {
    const track = trackByKey(key);
    if (!track || track.is_live) return;
    const context = ui.queueContext;
    const index = context.tracks.findIndex((item) => tkey(item) === key);
    if (index >= 0) {
        // Play the list the row belongs to, so “next” keeps going.
        engine.playQueue(context.tracks, index);
    } else {
        engine.playQueue([track]);
    }
    openPlayer();
}

function openPlaylistById(id, { push = true } = {}) {
    const playlist = store.playlists.find((item) => item.id === id);
    if (playlist) {
        ui.activePlaylist = playlist;
        ui.view = 'playlist';
        setNavActive('playlist');
        if (push) { try { history.pushState({ musicView: 'playlist', id }, ''); } catch { /* ignore */ } }
        renderPlaylistDetail();
        els.content.scrollTop = 0;
    }
}

async function openSharedPlaylist(grantId) {
    const grant = store.sharedPlaylists.find((item) => String(item.id) === String(grantId));
    if (!grant) { toast('Nie znaleziono udostępnionej playlisty', 'warning'); return; }
    try {
        const shared = await json(`/api/music/playlists/shared?owner=${encodeURIComponent(grant.owner)}&id=${encodeURIComponent(grant.resource)}`);
        ui.activePlaylist = { ...shared, read_only: true, name: shared.name || grant.label };
        ui.view = 'playlist';
        setNavActive('playlist');
        try { history.pushState({ musicView: 'playlist', id: shared.id }, ''); } catch { /* ignore */ }
        renderPlaylistDetail();
        els.content.scrollTop = 0;
    } catch (error) {
        toast(errorText(error), 'error');
    }
}

// ── boot ───────────────────────────────────────────────────────────────────

if (authed() && getToken()) {
    showApp();
    startApp().catch((error) => {
        logError('Music PWA boot failed', String(error));
        showLogin('Nie udało się wczytać aplikacji');
    });
} else {
    // Expired session + no network is a normal flight mode, not a sign-out:
    // unlock the Downloads view when finished tracks are on the device.
    offline.initOffline()
        .then(() => {
            if (navigator.onLine || !offline.hasAnyDownloads()) { showLogin(); return; }
            startApp({ offlineOnly: true }).catch((error) => {
                logError('Music offline boot failed', String(error));
                showLogin('Nie udało się wczytać pobranej muzyki');
            });
        })
        .catch(() => showLogin());
}
