// EthOS Music PWA — Store, localStorage preferences, auth/session and app state loading.
// Split 1:1 out of music.js; behaviour is unchanged.

import { getToken, setToken, getCurrentClaims } from '../core/api.js';
import { logWarn } from '../core/logger.js';
import { engine } from './player.js';
import { json, tkey, isEpisode } from './api.js';
import * as offline from './offline.js';
import { handleSharedLink, syncAllPodcastDownloads } from './actions.js';
import { $, els, errorText } from './dom.js';
import { updateDownloadsMenu } from './menus.js';
import { renderView } from './nav.js';
import { applyTheme, noteNetworkError, probeNet, setNet, setNetState } from './net.js';
import { openPlaylistById } from './playback.js';
import { updateMini, updatePlayer, wireEngine } from './player-ui.js';
import { loadDeviceState, patchDownloadBar, patchDownloads, patchStorageUi, reportDeviceCount } from './view-downloads.js';
import { updatePlaylistBadges } from './view-library.js';
import { openPodcast } from './view-podcasts.js';
import { wirePublicUi } from './wire.js';

export const HISTORY_KEY = 'ethos.music.searchHistory';

export const HISTORY_MAX = 12;

export const RATE_KEY = 'ethos.music.rate';

export const PODCAST_AUTO_KEY = 'ethos.music.podcastAuto';

export const PODCAST_AUTO_LIMIT = 5;

export const LIKED_PLAYLIST_ID = 'liked';

// Display name only — the server keeps its own fixed name for this playlist;
// identity is by LIKED_PLAYLIST_ID, and applyState() forces this label on every load.
export const LIKED_PLAYLIST_NAME = 'Liked tracks';

export const store = {
    liked: [],
    playlists: [],
    history: [],
    podcasts: { subscribed: [], episodes: {} },
    sharedPlaylists: [],
    radioFavorites: [],
    radioRecents: [],
    loaded: false,
};

export const ui = {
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
    verify: null,           // last "Check downloads" result
    errors: [],             // ring of network failures for the diagnostics view
    playError: null,        // { key, message } — last playback failure for the current track (#378)
    warmed: new Set(),      // video ids whose stream URL is already being resolved
    diagReport: '',
    appVersion: '',
    markerA: null,          // A–B loop start (seconds)
    eqPreset: 'flat',
    plQuery: '',
    replayGain: false,
    crossfade: 0,
    gapless: false,
};

export function apiPost(path, body) {
    return json(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
}

export function searchHistory() {
    try {
        const raw = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
        return Array.isArray(raw) ? raw.slice(0, HISTORY_MAX) : [];
    } catch { return []; }
}

export function pushSearchHistory(query) {
    const q = String(query || '').trim();
    if (!q) return;
    const next = [q, ...searchHistory().filter((item) => item.toLowerCase() !== q.toLowerCase())].slice(0, HISTORY_MAX);
    try { localStorage.setItem(HISTORY_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

export function podcastAutoIds() {
    try {
        const raw = JSON.parse(localStorage.getItem(PODCAST_AUTO_KEY) || '[]');
        if (Array.isArray(raw)) return new Set(raw.map(String));
        return new Set(Object.keys(raw || {}));
    } catch { return new Set(); }
}

export function isPodcastAuto(podcastId) {
    return !!podcastId && podcastAutoIds().has(String(podcastId));
}

export function setPodcastAuto(podcastId, on) {
    const ids = podcastAutoIds();
    if (on) ids.add(String(podcastId));
    else ids.delete(String(podcastId));
    try { localStorage.setItem(PODCAST_AUTO_KEY, JSON.stringify([...ids])); } catch { /* private mode */ }
}

export function ratePrefs() {
    try {
        const raw = JSON.parse(localStorage.getItem(RATE_KEY) || '{}');
        return {
            track: Number(raw?.track) > 0 ? Number(raw.track) : 1,
            episode: Number(raw?.episode) > 0 ? Number(raw.episode) : 1.25,
        };
    } catch { return { track: 1, episode: 1.25 }; }
}

export function saveRate(kind, rate) {
    const next = { ...ratePrefs(), [kind]: rate };
    try { localStorage.setItem(RATE_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

export function trackKind(track) {
    return track && isEpisode(track) ? 'episode' : 'track';
}

export function podcastRates() {
    try { return JSON.parse(localStorage.getItem('ethos.music.rateByPodcast') || '{}') || {}; } catch { return {}; }
}

export function podcastRate(podcastId) {
    if (!podcastId) return 0;
    const value = Number(podcastRates()[podcastId]);
    return value > 0 ? value : 0;
}

export function setPodcastRate(podcastId, rate) {
    if (!podcastId) return;
    const map = podcastRates();
    map[podcastId] = Number(rate) || 1;
    try { localStorage.setItem('ethos.music.rateByPodcast', JSON.stringify(map)); } catch { /* private mode */ }
}

export function introSkip(podcastId) {
    if (!podcastId) return 0;
    try {
        const map = JSON.parse(localStorage.getItem('ethos.music.skipIntro') || '{}');
        const value = Number(map[podcastId] || 0);
        return Number.isFinite(value) && value > 0 ? Math.min(300, value) : 0;
    } catch { return 0; }
}

export function setIntroSkip(podcastId, seconds) {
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

export function authed() {
    const payload = getCurrentClaims();
    if (!payload) return false;
    // A malformed token decodes to `{}`. Without the claims this app relies on
    // there is no session — render the login gate instead of the shell and wait
    // for the first 401 (QA-004).
    if (!payload.username && !payload.sub) return false;
    if (!payload.exp) return false;
    if (payload.exp * 1000 <= Date.now() + 5000) {
        try { localStorage.removeItem('token'); } catch { /* ignore */ }
        fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
        return false;
    }
    return true;
}

export function showLogin(message = '') {
    els.login.hidden = false;
    els.app.hidden = true;
    els.loginError.textContent = message;
    setTimeout(() => $('mu-username')?.focus(), 60);
}

export function showApp() {
    els.login.hidden = true;
    els.app.hidden = false;
}

export async function login(event) {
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
        if (!res.ok || !data.token) throw new Error(data.detail || 'Login failed');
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

export function logout() {
    try { localStorage.removeItem('token'); } catch { /* ignore */ }
    fetch('/api/auth/logout', { method: 'POST', keepalive: true }).catch(() => { /* ignore */ });
    setToken(null);
    engine.audio.pause();
    try { localStorage.removeItem('ethos.music.session'); } catch { /* ignore */ }
    showLogin();
}

export function applyState(state) {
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

export function likedPlaylist() {
    return store.playlists.find((playlist) => playlist.id === LIKED_PLAYLIST_ID) || null;
}

export async function loadState() {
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

export let _lastRefresh = 0;

export async function refreshLibrary({ force = false } = {}) {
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

export async function persistPlaylists() {
    offline.syncPlaylists(store.playlists);
}

export async function startApp({ offlineOnly = false } = {}) {
    showApp();
    applyTheme();
    // Load playback preferences
    try {
        ui.replayGain = localStorage.getItem('ethos.music.replayGain') === '1';
    } catch {}
    try {
        ui.crossfade = Number(localStorage.getItem('ethos.music.crossfade')) || 0;
    } catch {}
    try {
        ui.gapless = localStorage.getItem('ethos.music.gapless') === '1';
    } catch {}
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
        if (els.net) { els.net.textContent = 'Offline — downloaded tracks'; }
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

export function keepPlayedPrefs() {
    try { return JSON.parse(localStorage.getItem('ethos.music.keepPlayed') || '{}') || {}; } catch { return {}; }
}

export function keepPlayed(podcastId) {
    if (!podcastId) return 0;
    const value = Number(keepPlayedPrefs()[podcastId]);
    return Number.isFinite(value) && value > 0 ? Math.min(50, value) : 0;
}

export function setKeepPlayed(podcastId, count) {
    if (!podcastId) return 0;
    const next = Math.max(0, Math.min(50, Math.round(Number(count) || 0)));
    const map = keepPlayedPrefs();
    if (next > 0) map[podcastId] = next;
    else delete map[podcastId];
    try { localStorage.setItem('ethos.music.keepPlayed', JSON.stringify(map)); } catch { /* private mode */ }
    return next;
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "logout": async (_target, _act, _key) => { logout(); return; 
    },
};
