// EthOS Music — device downloads for the /music PWA (IndexedDB Blobs).
//
// One row per track/episode. The row is the single source of truth for the UI:
// status, bytes, rate and ETA are kept live here and the views only paint them.
//
// Change notifications carry a *reason* so the Downloads list can patch a row in
// place instead of rebuilding the view on every progress tick:
//   'progress'  → only bytes/rate/eta moved (at most 4×/s per track)
//   'structure' → rows appeared/vanished/changed status/pinned
//   'storage'   → storage.estimate() was refreshed
//
// Statuses: queued | downloading | paused | waiting | done | failed | cancelled.
// `paused` and `cancelled` keep the bytes already on the device, so resuming
// continues from the stored parts with `Range: bytes=<done>-`.

import { apiFetch } from '../core/api.js';
import { startTask } from '../core/progress.js';
import { notify } from '../core/notification-center.js';
import { logError, logInfo, logWarn } from '../core/logger.js';
import { formatBytes } from '../core/utils.js';
import {
    backgroundDownloadSupported, startBackgroundDownload, waitBackgroundDownload,
    backgroundResult, backgroundDownloadState, clearBackgroundResult,
    abortBackgroundDownload, sweepBackgroundResults,
} from '../core/background-download.js';
import { artUrl, downloadSrc, tkey } from './api.js';
import * as audio from './audio-store.js';

const DB_NAME = 'ethos-music-db';
const DB_VERSION = 1;
const ROWS = 'rows';
const BLOBS = 'blobs';
const META = 'meta';

const PARALLEL_KEY = 'ethos.music.parallel';
const PARALLEL_CHOICES = [1, 2, 4, 6];
const DEFAULT_PARALLEL = 4;
const PROGRESS_MS = 250;         // repaint budget per row while bytes stream in
const QUOTA_STOP = 0.92;
const STATE_KEY = 'library';
const AUTO_KEY = 'ethos.music.autooffline';
const CAP_KEY = 'ethos.music.maxBytes';
const WIFI_KEY = 'ethos.music.wifiOnly';
const PREFETCH_KEY = 'ethos.music.prefetchPerPlaylist';
const PAUSE_META = 'paused';
const POSITION_PREFIX = 'pos:';
const AUDIO_META = 'audioStoreVersion';
const AUDIO_VERSION = 1;
const VERIFY_META = 'lastVerify';
const RATE_WINDOW_MS = 2000;     // moving-average window for the transfer rate
const STORAGE_MS = 5000;         // storage.estimate() sampling while downloading
const URL_LIMIT = 6;             // audio object URLs kept alive (blob references)
const THUMB_LIMIT = 48;
const ORPHAN_CHECKS = 25;        // rows verified per start (missing blob → re-queue)
const NAS_INDEX_MAX = 5000;      // NAS library entries kept for restore-from-NAS
const COUNT_KEY = 'ethos.music.offline.count';
const REMOVED_KEY = 'ethos.music.removed';
const REMOVED_MAX = 500;
const LOST_ACK_KEY = 'ethos.music.offline.lostAck';
const MIRROR_ACK_KEY = 'ethos.music.offline.mirrorAck';

/** Rows that still represent work for the batch task. */
const ACTIVE = new Set(['queued', 'downloading', 'waiting']);

let _db = null;
let _rows = [];
let _index = new Map();
let _queue = [];
let _inflight = 0;
let _paused = false;
let _pauseReason = '';
let _onChange = null;
let _storage = null;
let _urls = new Map();
let _urlOrder = [];
let _thumbOrder = [];
let _task = null;
let _batchKeys = new Set();
let _keepKeys = new Set();      // playback window: never evict / never clean up
let _quotaNotified = false;
let _lastProgress = new Map();
let _rate = new Map();
let _lastStorageAt = 0;
let _audioMode = 'idb';   // opfs | idb — where the audio files live
let _persisted = false;
let _nasIndex = new Map();       // video_id → { name, url } (NAS library copies)
const _cancelled = new Set();
const _keepPartial = new Set();   // a user cancel keeps the bytes: resume with Range
const _controllers = new Map();
const _runIds = new Map();

const _bgTags = new Map();
const _bgWatchers = new Map();
const _bgFailed = new Set();

const _retryTimers = new Map();
const _retryTries = new Map();

function openDb() {
    if (_db) return Promise.resolve(_db);
    return new Promise((resolve, reject) => {
        if (!('indexedDB' in window)) { reject(new Error('IndexedDB unavailable')); return; }
        const request = indexedDB.open(DB_NAME, DB_VERSION);
        request.onupgradeneeded = () => {
            const db = request.result;
            if (!db.objectStoreNames.contains(ROWS)) db.createObjectStore(ROWS, { keyPath: 'key' });
            if (!db.objectStoreNames.contains(BLOBS)) db.createObjectStore(BLOBS, { keyPath: 'key' });
            if (!db.objectStoreNames.contains(META)) db.createObjectStore(META, { keyPath: 'k' });
        };
        request.onsuccess = () => { _db = request.result; resolve(_db); };
        request.onerror = () => reject(request.error || new Error('IndexedDB failed'));
    });
}

function dbTx(store, mode, fn) {
    return openDb().then((db) => new Promise((resolve, reject) => {
        const tx = db.transaction(store, mode);
        const result = fn(tx.objectStore(store));
        tx.oncomplete = () => resolve(result?.result);
        tx.onerror = () => reject(tx.error);
        tx.onabort = () => reject(tx.error);
    }));
}

const dbGet = (store, key) => dbTx(store, 'readonly', (s) => s.get(key));
const dbPut = (store, value) => dbTx(store, 'readwrite', (s) => s.put(value));
const dbDel = (store, key) => dbTx(store, 'readwrite', (s) => s.delete(key));
const dbAll = (store) => dbTx(store, 'readonly', (s) => s.getAll());

export async function initOffline(onChange) {
    _onChange = typeof onChange === 'function' ? onChange : null;
    let rows = [];
    try { rows = await dbAll(ROWS); } catch (error) { logWarn('Music offline store unavailable', String(error)); }

    rows = await migrateKeys(rows);
    _audioMode = audio.available() ? 'opfs' : 'idb';

    let bgResults = [];
    try { bgResults = await sweepBackgroundResults('music'); } catch { bgResults = []; }
    const byTag = new Map(bgResults.map((result) => [result.tag, result]));
    const finished = [];
    const reattach = [];
    const touched = new Set();
    _rows = [];
    for (const row of rows) {
        const next = { ...row };
        if (next.status === 'downloading' && next.bg_tag) {
            const result = byTag.get(next.bg_tag) || await backgroundResult(next.bg_tag, { waitMs: 2000 });
            if (!result && await backgroundDownloadState(next.bg_tag)) {
                reattach.push(next);
                _rows.push(next);
                continue;
            }
            const tag = next.bg_tag;
            next.bg_tag = '';
            touched.add(next.key);
            const stored = result?.ok ? await dbGet(BLOBS, next.key).catch(() => null) : null;
            if (stored?.audio) {
                next.status = 'done';
                next.bytes = stored.audio.size;
                next.bytes_total = stored.audio.size;
                next.parts = [];
                next.error = '';
                next.completed_at = Number(next.completed_at) || Date.now();
                finished.push({ row: next, tag });
            } else {

                _bgFailed.add(next.key);
                next.status = 'queued';
                next.error = '';
            }
        } else if (next.status === 'downloading') {

            next.status = 'queued';
            next.error = '';
            touched.add(next.key);
        }
        _rows.push(next);
    }
    _rows.sort((a, b) => (b.added_at || 0) - (a.added_at || 0));
    reindex();
    for (const key of touched) {
        const row = _index.get(key);
        if (row) await dbPut(ROWS, row).catch(() => {});
    }
    for (const { row, tag } of finished) {
        clearBackgroundResult(tag).catch(() => {});
        if (row.track) storeCover(row.key, row.track).catch(() => {});
    }

    // A pause survives a reload: without this the queue looks stalled/broken.
    let pauseMeta = null;
    try { pauseMeta = await dbGet(META, PAUSE_META); } catch { pauseMeta = null; }
    if (pauseMeta?.reason) {
        _paused = true;
        _pauseReason = String(pauseMeta.reason || 'manual');
    }

    for (const row of _rows) {
        if (row.status === 'waiting' && row.retry && row.track) {
            upsert({ ...row, status: _paused ? 'paused' : 'queued', error: '' });
            dbPut(ROWS, _index.get(row.key)).catch(() => {});
        }
        const current = _index.get(row.key);
        if (current && current.status === 'queued' && current.track
                && !_queue.some((item) => item.key === current.key)) {
            _queue.push({ key: current.key, track: current.track, kind: current.kind });
        }
    }
    await refreshStorage();
    // `persist()` may block for seconds on Android while the browser decides;
    // it must not delay the first paint. Ask for it, then report the result.
    requestPersist()
        .then((ok) => {
            _persisted = ok;
            notifyChange('storage');
        })
        .catch(() => {});
    notifyChange('structure');
    for (const row of reattach) resumeBackgroundRow(row);
    migrateAudio().catch(() => {});
    sweepOrphans().catch(() => {});
    if (_queue.length && navigator.onLine !== false && !_paused) pump();
    return _rows;
}

/** Keys used to be `id|title`; a title change on the server orphaned the audio.
 *
 * Rows written by an older client are re-keyed here (blob + parts + row) so the
 * migration is idempotent and costs nothing once everything matches.
 */
async function migrateKeys(rows) {
    let moved = 0;
    const seen = new Map();
    for (const row of rows) {
        if (!row.track) continue;
        let next = '';
        try { next = tkey(row.track); } catch { next = ''; }
        if (!next) continue;
        if (next !== row.key) {
            const record = await dbGet(BLOBS, row.key).catch(() => null);
            if (record) {
                await dbPut(BLOBS, { ...record, key: next }).catch(() => {});
                await dbDel(BLOBS, row.key).catch(() => {});
            }
            for (const part of (Array.isArray(row.parts) ? row.parts : [])) {
                const from = partKey(row.key, Number(part.index));
                const to = partKey(next, Number(part.index));
                const partRecord = await dbGet(BLOBS, from).catch(() => null);
                if (partRecord) {
                    await dbPut(BLOBS, { ...partRecord, key: to }).catch(() => {});
                    await dbDel(BLOBS, from).catch(() => {});
                }
            }
            await dbDel(ROWS, row.key).catch(() => {});
            row.key = next;
            moved += 1;
        }
        const other = seen.get(row.key);
        if (other) {
            // Two rows collapsed into one key: keep the usable copy.
            const keep = statusRank(row.status) >= statusRank(other.status) ? row : other;
            const drop = keep === row ? other : row;
            await dbDel(BLOBS, drop.key).catch(() => {});
            await dbDel(ROWS, drop.key).catch(() => {});
            rows = rows.filter((entry) => entry !== drop);
            seen.set(row.key, keep);
        } else {
            seen.set(row.key, row);
        }
    }
    if (moved) logInfo('Music download keys migrated', `${moved} rows`);
    return rows;
}

function statusRank(status) {
    return ['downloading', 'queued', 'waiting', 'paused', 'done', 'failed', 'cancelled'].indexOf(status);
}

function reindex() {
    _index = new Map(_rows.map((row) => [row.key, row]));
}

function notifyChange(reason = 'structure', key = '') {
    if (!_onChange) return;
    try {
        _onChange({ reason, key, rows: downloadsSnapshot(), storage: _storage, paused: _paused, pauseReason: _pauseReason });
    } catch {  }
}

function upsert(row, reason = 'structure', key = '') {
    const index = _rows.findIndex((entry) => entry.key === row.key);
    if (index >= 0) _rows[index] = { ..._rows[index], ...row };
    else _rows.unshift(row);
    reindex();
    notifyChange(reason, key);
    return _index.get(row.key);
}

export function downloadsSnapshot() {
    return _rows.slice();
}

/** True when at least one finished track is stored on the device. */
export function hasAnyDownloads() {
    return _rows.some((row) => row.status === 'done');
}

export function totalBytes() {
    return _rows.reduce((sum, row) => sum + (Number(row.bytes) || 0), 0);
}

/** Lowercase without diacritics, so "zolc" finds "Żółć". */
function normalise(text) {
    return String(text || '')
        .toLowerCase()
        .replace(/ł/g, 'l')
        .normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '');
}

/**
 * Search the tracks that are already on the device — the offline search.
 * Tokens are AND-ed, diacritics and case are ignored; only finished rows match.
 */
export function searchLocal(query, { limit = 50 } = {}) {
    const tokens = normalise(query).split(/\s+/).filter(Boolean);
    if (!tokens.length) return [];
    const out = [];
    for (const row of _rows) {
        if (row.status !== 'done' || !row.track) continue;
        const haystack = normalise(`${row.track.title || ''} ${row.track.artist || ''}`);
        if (!tokens.every((token) => haystack.includes(token))) continue;
        out.push({ ...row.track, local: true });
        if (out.length >= limit) break;
    }
    return out;
}

/** Counters for the Downloads header (tracks, bytes, work in flight). */
export function stats() {
    let count = 0;
    let bytes = 0;
    let pending = 0;
    let orphaned = 0;
    for (const row of _rows) {
        if (row.status === 'done') {
            count += 1;
            bytes += Number(row.bytes) || 0;
            if (row.orphan) orphaned += 1;
        } else if (ACTIVE.has(row.status) || row.status === 'paused') {
            pending += 1;
        }
    }
    return { count, bytes, pending, orphaned, total: _rows.length, store: _audioMode, persisted: _persisted };
}

export async function refreshStorage() {
    try {
        if (!navigator.storage?.estimate) { _storage = null; return null; }
        const estimate = await navigator.storage.estimate();
        _storage = { usage: Number(estimate.usage) || 0, quota: Number(estimate.quota) || 0 };
        _lastStorageAt = Date.now();
    } catch {
        _storage = null;
    }
    return _storage;
}

export function storageInfo() {
    return _storage;
}

export function isPaused() {
    return _paused;
}

export function pauseReason() {
    return _pauseReason;
}

export function hasLocal(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    return _index.get(key)?.status === 'done';
}

export function rowFor(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    return _index.get(key) || null;
}

// ── Object URLs (bounded) ──────────────────────────────────────────────────
// A URL keeps its Blob alive in memory. Six recent tracks + the playback window
// are plenty; anything else is re-read from IndexedDB on demand.

function touchOrder(order, key) {
    const at = order.indexOf(key);
    if (at >= 0) order.splice(at, 1);
    order.push(key);
}

function evict(order, limit, prefix = '') {
    while (order.length > limit) {
        const victim = order.find((key) => !_keepKeys.has(key) && key !== order[order.length - 1]);
        if (!victim) break;
        const url = _urls.get(`${prefix}${victim}`);
        if (url) {
            try { URL.revokeObjectURL(url); } catch {  }
            _urls.delete(`${prefix}${victim}`);
        }
        order.splice(order.indexOf(victim), 1);
    }
}

/** Object URL for a downloaded track (null when it is not on the device). */
export async function localAudio(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    const row = _index.get(key);
    if (!row || row.status !== 'done') return null;
    const cached = _urls.get(key);
    if (cached) { touchOrder(_urlOrder, key); return cached; }
    try {
        const file = await audio.get(key);
        if (file) return rememberUrl(key, file);
    } catch { /* fall back to the IndexedDB copy */ }
    try {
        const blob = await dbGet(BLOBS, key);
        if (!blob?.audio) return null;
        return rememberUrl(key, blob.audio);
    } catch (error) {
        logWarn('Music offline blob missing', `${key}: ${error}`);
        return null;
    }
}

function rememberUrl(key, blob) {
    const url = URL.createObjectURL(blob);
    _urls.set(key, url);
    _urlOrder.push(key);
    evict(_urlOrder, URL_LIMIT);
    return url;
}

/** Where the audio files live: `opfs` (durable) or `idb` (fallback). */
export function audioMode() {
    return _audioMode;
}

/** True when the browser granted persistent storage (no eviction under pressure). */
export async function isPersisted() {
    if (_persisted) return true;
    _persisted = await requestPersist();
    return _persisted;
}

export async function requestPersist() {
    try {
        if (!navigator.storage?.persist) return false;
        if (await navigator.storage.persisted?.()) return true;
        await navigator.storage.persist();
        return !!(await navigator.storage.persisted?.());
    } catch {
        return false;
    }
}

/**
 * Move audio out of IndexedDB into OPFS once (blobs stay until the copy is
 * verified). Safe to interrupt: a blob is deleted only after its file exists
 * with the same size, so a restart resumes where it stopped.
 */
async function migrateAudio() {
    if (!audio.available()) { _audioMode = 'idb'; return; }
    let meta = null;
    try { meta = await dbGet(META, AUDIO_META); } catch { meta = null; }
    if (Number(meta?.version) >= AUDIO_VERSION) return;
    let moved = 0;
    let failed = 0;
    for (const row of _rows.slice()) {
        if (row.status !== 'done') continue;
        const existing = await audio.get(row.key).catch(() => null);
        if (existing) continue;
        const record = await dbGet(BLOBS, row.key).catch(() => null);
        if (!record?.audio) continue;
        const size = await audio.save(row.key, record.audio);
        if (!size || size !== record.audio.size) { failed += 1; continue; }
        await dbPut(BLOBS, { key: row.key, audio: null, thumb: record.thumb || null, type: record.type || '' })
            .catch(() => {});
        moved += 1;
    }
    if (!failed) {
        await dbPut(META, { k: AUDIO_META, version: AUDIO_VERSION, at: Date.now(), moved }).catch(() => {});
    }
    _audioMode = 'opfs';
    if (moved) logInfo('Music audio moved to OPFS', `${moved} files`);
    if (failed) logWarn('Music audio migration incomplete', `${failed} files keep their IndexedDB copy`);
}

/** Does this row still have playable audio somewhere? */
async function hasAudio(key) {
    const file = await audio.get(key).catch(() => null);
    if (file?.size > 0) return file.size;
    const record = await dbGet(BLOBS, key).catch(() => null);
    return record?.audio?.size || 0;
}

/**
 * The NAS library is the cheapest source for a download that went missing on the
 * device (cleared site data, reinstall): copying it over the LAN beats yt-dlp.
 */
export function setNasLibrary(items) {
    const next = new Map();
    for (const item of items || []) {
        const id = String(item?.video_id || '').trim();
        const name = String(item?.name || '').trim();
        if (!id || !name) continue;
        if (next.size >= NAS_INDEX_MAX) break;
        next.set(id, {
            name,
            url: String(item.url || '').startsWith('/api/')
                ? String(item.url)
                : `/api/music/library-file?name=${encodeURIComponent(name)}`,
        });
    }
    _nasIndex = next;
    return _nasIndex.size;
}

/** Same-origin NAS URL for this track, or '' when the library does not have it. */
export function nasSource(track) {
    const id = String(track?.id || '').trim();
    if (!id || !_nasIndex.size) return '';
    const hit = _nasIndex.get(id);
    return hit ? hit.url : '';
}

/** Counts written to localStorage so a wiped device is recognisable next time. */
function writeDownloadCount() {
    try {
        const count = _rows.filter((row) => row.status === 'done').length;
        localStorage.setItem(COUNT_KEY, String(count));
        if (count > 0) localStorage.removeItem(LOST_ACK_KEY);
    } catch { /* private mode */ }
}

/** How many downloads the device had the last time this code ran. */
export function lastKnownCount() {
    try { return Number(localStorage.getItem(COUNT_KEY)) || 0; } catch { return 0; }
}

/**
 * The device used to hold downloads and now holds none — usually cleared site
 * data (or a reinstall). The mirror must not silently re-download everything;
 * the Downloads view offers "restore from NAS" / "download again" instead.
 */
/** True once this device agreed to mirror playlists (a wipe resets it). */
export function mirrorAcknowledged() {
    try { return localStorage.getItem(MIRROR_ACK_KEY) === '1'; } catch { return false; }
}

/** Remember the decision — after this the mirror runs on its own. */
export function acknowledgeMirror() {
    try { localStorage.setItem(MIRROR_ACK_KEY, '1'); } catch { /* private mode */ }
}

/**
 * A device with no downloads that never agreed to mirroring: a fresh install or
 * one whose data was cleared (history + site data also wipes localStorage, so
 * there is no marker to rely on). It must be asked once instead of downloading
 * every playlist track again.
 */
export function needsMirrorDecision() {
    if (!isAutoDownload()) return false;
    if (_rows.some((row) => row.status === 'done')) return false;
    return !mirrorAcknowledged();
}

export function downloadsLost() {
    if (_rows.some((row) => row.status === 'done')) return false;
    if (lastKnownCount() <= 0) return false;
    try { return localStorage.getItem(LOST_ACK_KEY) !== '1'; } catch { return false; }
}

/** The user answered the "downloads are gone" card — stop asking. */
export function acknowledgeLost() {
    try { localStorage.setItem(LOST_ACK_KEY, '1'); } catch { /* private mode */ }
}

function readRemoved() {
    try {
        const raw = JSON.parse(localStorage.getItem(REMOVED_KEY) || '[]');
        return Array.isArray(raw) ? raw.filter((key) => typeof key === 'string') : [];
    } catch { return []; }
}

function isRemoved(key) {
    return readRemoved().includes(String(key));
}

/** A user removal is sticky: the mirror must not resurrect it after a wipe. */
function rememberRemoved(key) {
    const next = [String(key), ...readRemoved().filter((item) => item !== String(key))].slice(0, REMOVED_MAX);
    try { localStorage.setItem(REMOVED_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

function forgetRemoved(key) {
    const next = readRemoved().filter((item) => item !== String(key));
    try { localStorage.setItem(REMOVED_KEY, JSON.stringify(next)); } catch { /* private mode */ }
}

/** True when the user removed this track by hand (kept across history clears). */
export function wasRemoved(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    return isRemoved(key);
}

/**
 * "Sprawdź pobrane": verify every finished row against the storage. Missing or
 * truncated files are re-queued (never silently dropped).
 */
export async function verifyAll() {
    let checked = 0;
    let missing = 0;
    let requeued = 0;
    for (const row of _rows.slice()) {
        if (row.status !== 'done' || !row.track) continue;
        checked += 1;
        const size = await hasAudio(row.key);
        const expected = Number(row.bytes) || 0;
        const ok = size > 0 && (!expected || size >= expected * 0.99);
        if (ok) {
            if (row.verified !== true || !row.verified_at) {
                upsert({ ...row, verified: true, verified_at: Date.now() }, 'progress', row.key);
                await dbPut(ROWS, _index.get(row.key)).catch(() => {});
            }
            continue;
        }
        if (isRemoved(row.key)) continue;   // the user deleted it on purpose
        missing += 1;
        _cancelled.delete(row.key);
        enqueue({ key: row.key, track: row.track, kind: row.kind }, { pinned: !!row.pinned });
        requeued += 1;
    }
    await dbPut(META, { k: VERIFY_META, at: Date.now(), checked, missing }).catch(() => {});
    writeDownloadCount();
    if (requeued) pump();
    logInfo('Music downloads verified', `${checked} checked, ${missing} re-queued`);
    return { checked, missing, requeued };
}

export async function lastVerify() {
    try {
        const row = await dbGet(META, VERIFY_META);
        return row ? { at: Number(row.at) || 0, checked: Number(row.checked) || 0, missing: Number(row.missing) || 0 } : null;
    } catch {
        return null;
    }
}

/** Rows that left every playlist: kept on the device until the user decides. */
export function orphans() {
    return _rows.filter((row) => row.orphan && row.status !== 'queued' && row.status !== 'downloading');
}

/** Pin an orphan so the mirror will never touch it again. */
export async function pinRow(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    const row = _index.get(key);
    if (!row) return false;
    upsert({ ...row, pinned: true, orphan: false, orphaned_at: 0 }, 'structure');
    await dbPut(ROWS, _index.get(key)).catch(() => {});
    return true;
}

/** Delete the given orphans (the only path that frees their space). */
export async function deleteRows(keys) {
    let removed = 0;
    for (const key of keys || []) {
        const row = _index.get(String(key));
        if (!row) continue;
        await removeRow(row.key, { silent: true });
        removed += 1;
    }
    if (removed) {
        notifyChange('structure');
        await refreshStorage();
        notifyChange('storage');
    }
    return removed;
}

/** Object URL for a stored cover (falls back to the network in views). */
export async function localThumb(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    const cacheKey = `thumb:${key}`;
    if (_urls.has(cacheKey)) { touchOrder(_thumbOrder, key); return _urls.get(cacheKey); }
    try {
        const blob = await dbGet(BLOBS, key);
        if (!blob?.thumb) return null;
        const url = URL.createObjectURL(blob.thumb);
        _urls.set(cacheKey, url);
        _thumbOrder.push(key);
        evict(_thumbOrder, THUMB_LIMIT, 'thumb:');
        return url;
    } catch {
        return null;
    }
}

export function isAutoDownload() {
    try { return localStorage.getItem(AUTO_KEY) !== '0'; } catch { return true; }
}

export function setAutoDownload(on) {
    if (on) acknowledgeMirror();
    try { localStorage.setItem(AUTO_KEY, on ? '1' : '0'); } catch {  }
}

/** Only transfer on Wi-Fi/Ethernet (Chromium reports the connection type). */
export function isWifiOnly() {
    try { return localStorage.getItem(WIFI_KEY) === '1'; } catch { return false; }
}

/**
 * Wi-Fi/Ethernet only? `navigator.connection.type` is Chromium-only and often
 * `undefined` on Android (only `effectiveType` exists there), so an unknown
 * type counts as allowed — the switch must never block a download silently.
 */
function onWifi() {
    try {
        const type = navigator.connection?.type;
        if (!type) return true;
        return type === 'wifi' || type === 'ethernet';
    } catch {
        return true;
    }
}

export function setWifiOnly(on) {
    try {
        if (on) localStorage.setItem(WIFI_KEY, '1');
        else localStorage.removeItem(WIFI_KEY);
    } catch { /* private mode */ }
    if (!on) resumeDownloads();
    else if (!onWifi()) pauseDownloads('wifi');
    notifyChange('structure');
    return !!on;
}

/** How many tracks per playlist the mirror fetches (0 = all). */
export function prefetchPerPlaylist() {
    try {
        const value = Number(localStorage.getItem(PREFETCH_KEY));
        return Number.isFinite(value) && value > 0 ? Math.min(500, Math.floor(value)) : 0;
    } catch {
        return 0;
    }
}

export function setPrefetchPerPlaylist(value) {
    const next = Math.max(0, Math.min(500, Number(value) || 0));
    try {
        if (next > 0) localStorage.setItem(PREFETCH_KEY, String(next));
        else localStorage.removeItem(PREFETCH_KEY);
    } catch { /* private mode */ }
    return next;
}

/** Pause/resume when the link type changes (Chromium fires `change`). */
try {
    navigator.connection?.addEventListener?.('change', () => {
        if (!isWifiOnly()) return;
        if (onWifi()) {
            if (_paused && _pauseReason === 'wifi') resumeDownloads();
        } else if (!_paused) {
            pauseDownloads('wifi');
        }
        notifyChange('structure');
    });
} catch { /* unsupported browser */ }

/** Optional user cap in bytes (0 = only the 92 % device-quota guard applies). */
export function maxBytes() {
    try {
        const value = Number(localStorage.getItem(CAP_KEY));
        return Number.isFinite(value) && value > 0 ? value : 0;
    } catch {
        return 0;
    }
}

export function setMaxBytes(value) {
    const next = Math.max(0, Number(value) || 0);
    try {
        if (next > 0) localStorage.setItem(CAP_KEY, String(next));
        else localStorage.removeItem(CAP_KEY);
    } catch {  }
    _quotaNotified = false;
    notifyChange('storage');
    return next;
}

/** How many tracks are fetched at the same time (user setting, default 4). */
export function downloadParallelism() {
    try {
        const value = Number(localStorage.getItem(PARALLEL_KEY));
        return PARALLEL_CHOICES.includes(value) ? value : DEFAULT_PARALLEL;
    } catch {
        return DEFAULT_PARALLEL;
    }
}

export function setDownloadParallelism(value) {
    const next = Number(value);
    if (!PARALLEL_CHOICES.includes(next)) return downloadParallelism();
    try { localStorage.setItem(PARALLEL_KEY, String(next)); } catch {  }

    pump();
    return next;
}

/**
 * Bring the device in line with the playlists: download every track that is
 * missing and drop audio for tracks no longer in any playlist.
 *
 * The cleanup is skipped for an empty set — an empty document is usually a
 * failed load, and deleting the user's music over it would be irreversible.
 * Rows the user cancelled by hand are left alone; the mirror must not undo an
 * explicit choice on the next foreground refresh.
 */
export async function syncPlaylists(playlists) {
    if (!isAutoDownload()) return;
    const doneCount = _rows.filter((row) => row.status === 'done').length;
    // Fresh install or wiped data: ask once instead of downloading everything.
    // An install that still has its files keeps mirroring on its own.
    if (doneCount === 0 && !mirrorAcknowledged()) return;
    if (doneCount > 0 && !mirrorAcknowledged()) acknowledgeMirror();
    if (downloadsLost()) return;
    const desired = new Map();
    const prefetch = prefetchPerPlaylist();
    (playlists || []).forEach((playlist) => {
        // A per-playlist budget keeps a huge playlist from filling the device:
        // the first N tracks are mirrored, the rest stay one tap away.
        const tracks = prefetch > 0 ? (playlist.tracks || []).slice(0, prefetch) : (playlist.tracks || []);
        tracks.forEach((track) => {
            if (track && (track.id || track.file_url)) desired.set(tkey(track), track);
        });
    });
    if (!desired.size) return;

    let changed = 0;
    for (const row of _rows.slice()) {
        if (row.kind !== 'track' || row.pinned || desired.has(row.key)) continue;
        if (row.status === 'cancelled' || row.orphan) continue;
        if (_keepKeys.has(row.key) || isRemoved(row.key)) continue;
        // Never delete: a track that left every playlist is kept on the device
        // and only marked as an orphan ("Konserwacja" frees it on request).
        upsert({ ...row, orphan: true, orphaned_at: Date.now() }, 'structure');
        dbPut(ROWS, _index.get(row.key)).catch(() => {});
        changed += 1;
    }
    desired.forEach((track, key) => {
        const row = _index.get(key);
        if (row?.orphan) {
            upsert({ ...row, orphan: false, orphaned_at: 0 }, 'structure');
            dbPut(ROWS, _index.get(row.key)).catch(() => {});
            return;
        }
        if (row && (['done', 'queued', 'downloading', 'waiting', 'paused', 'cancelled'].includes(row.status)
                || row.pinned)) return;
        enqueue({ key, track, kind: 'track' }, { pinned: false });
    });
    if (changed) {
        notifyChange('structure');
        await refreshStorage();
    }
    pump();
}

/** Explicit download of one track (row menu). Kept even outside a playlist. */
export function downloadTrack(track) {
    const key = tkey(track);
    if (!key.trim() || !(track.id || track.file_url)) return false;
    enqueue({ key, track, kind: 'track' }, { pinned: true });
    pump();
    return true;
}

/** "Download this playlist": mirrors the playlist, so removing a track from it
 * (or the whole playlist) still frees the space later. */
export function downloadPlaylist(tracks) {
    let queued = 0;
    (tracks || []).forEach((track) => {
        const key = tkey(track);
        if (!key.trim() || !(track.id || track.file_url)) return;
        if (hasLocal(key)) return;
        enqueue({ key, track, kind: 'track' }, { pinned: false });
        queued += 1;
    });
    pump();
    return queued;
}

/** Explicit download of one podcast episode. */
export function downloadEpisode(track) {
    const key = tkey(track);
    if (!key.trim() || !(track.file_url || track.id)) return false;
    enqueue({ key, track: { ...track, is_episode: true }, kind: 'episode' }, { pinned: true });
    pump();
    return true;
}

function enqueue(item, { pinned = false } = {}) {
    const existing = _index.get(item.key);

    _cancelled.delete(item.key);
    forgetRemoved(item.key);   // the user asked for it again
    const row = {
        key: item.key,
        kind: item.kind,
        track: item.track,
        // A paused queue must show new work as paused, not as "w kolejce"
        // forever (the pump will not start it until the user resumes).
        status: _paused ? 'paused' : 'queued',
        bytes: existing?.bytes || 0,

        parts: existing?.parts || [],
        pinned: pinned || !!existing?.pinned,
        error: '',
        retry: false,
        cancelled_at: 0,
        rate: 0,
        eta: 0,
        added_at: existing?.added_at || Date.now(),
    };
    upsert(row);
    dbPut(ROWS, _index.get(row.key)).catch((error) => logError('Music download row not saved', String(error)));
    if (!_queue.some((entry) => entry.key === item.key)) _queue.push(item);
    if (_task) { _batchKeys.add(item.key); batchTaskTick(); }
}

async function pump() {
    if (_paused) {
        if (_inflight === 0 && _queue.length === 0) finishBatch();
        return;
    }
    const parallel = downloadParallelism();
    while (_inflight < parallel && _queue.length) {
        const item = _queue.shift();
        if (!_index.get(item.key)) continue;
        _inflight += 1;
        runDownload(item)
            .catch((error) => logError('Music download failed', String(error)))
            .finally(() => { _inflight -= 1; pump(); });
    }
    if (_inflight === 0 && _queue.length === 0) finishBatch();
}

async function quotaExceeded() {
    const cap = maxBytes();
    if (cap > 0 && totalBytes() >= cap) return 'cap';
    const storage = await refreshStorage();
    if (!storage?.quota) return false;
    return storage.usage / storage.quota > QUOTA_STOP ? 'quota' : false;
}

function canBackgroundTransfer(row) {

    return backgroundDownloadSupported()
        && !_bgFailed.has(row.key)
        && !(Array.isArray(row.parts) && row.parts.length)
        && !(Number(row.bytes) > 0);
}

function isTransient(error) {
    const status = Number(error?.status) || 0;
    if (status >= 400 && status < 500) return false;
    return true;
}

function clearRetry(key) {
    const timer = _retryTimers.get(key);
    if (timer) clearTimeout(timer);
    _retryTimers.delete(key);
}

function scheduleRetry(key) {
    const row = _index.get(key);
    if (!row || _cancelled.has(key)) return;
    const attempt = (_retryTries.get(key) || 0) + 1;
    _retryTries.set(key, attempt);
    const delay = [5000, 15000, 30000, 60000, 120000][Math.min(attempt - 1, 4)];
    clearRetry(key);
    upsert({ ...row, status: 'waiting', retry: true, error: 'Serwer niedostępny — ponawiam…' });
    dbPut(ROWS, _index.get(key)).catch(() => {});
    _retryTimers.set(key, setTimeout(() => {
        _retryTimers.delete(key);
        const current = _index.get(key);
        if (!current || _cancelled.has(key)) return;
        if (navigator.onLine === false) { scheduleRetry(key); return; }
        if (_paused) { upsert({ ...current, status: 'paused', retry: true }); dbPut(ROWS, _index.get(key)).catch(() => {}); return; }
        upsert({ ...current, status: 'queued', error: '', retry: true });
        dbPut(ROWS, _index.get(key)).catch(() => {});
        _queue.push({ key, track: current.track, kind: current.kind });
        pump();
    }, delay));
}

/** Server is back (online event / app visible): retry without waiting. */
export function resumeServerErrors() {
    for (const row of _rows) {
        if (row.status !== 'waiting' || !row.retry) continue;
        clearRetry(row.key);
        upsert({ ...row, status: 'queued', error: '' });
        dbPut(ROWS, _index.get(row.key)).catch(() => {});
        if (row.track && !_queue.some((item) => item.key === row.key)) {
            _queue.push({ key: row.key, track: row.track, kind: row.kind });
        }
    }
    pump();
}

// ── pause / resume / cancel ────────────────────────────────────────────────

function persistPause() {
    if (_paused) dbPut(META, { k: PAUSE_META, reason: _pauseReason, at: Date.now() }).catch(() => {});
    else dbDel(META, PAUSE_META).catch(() => {});
}

/** Stop starting new transfers. In-flight ones finish; their bytes are kept. */
export async function pauseDownloads(reason = 'manual') {
    _paused = true;
    _pauseReason = reason;
    for (const row of _rows.slice()) {
        if (row.status === 'queued') {
            upsert({ ...row, status: 'paused', error: '' }, 'structure');
            dbPut(ROWS, _index.get(row.key)).catch(() => {});
        }
    }
    persistPause();
    if (_task) _task.update({ detail: 'Wstrzymane — wznów, aby dokończyć' });
    notifyChange('structure');
}

export async function resumeDownloads() {
    _paused = false;
    _pauseReason = '';
    _quotaNotified = false;
    persistPause();
    for (const row of _rows) {
        if (row.status === 'paused' || (row.status === 'waiting' && !row.retry)) {
            clearRetry(row.key);
            _cancelled.delete(row.key);
            upsert({ ...row, status: 'queued', retry: false, error: '' });
            dbPut(ROWS, _index.get(row.key)).catch(() => {});
        }
    }
    _rows.filter((row) => row.status === 'queued').forEach((row) => {
        if (row.track && !_queue.some((item) => item.key === row.key)) {
            _queue.push({ key: row.key, track: row.track, kind: row.kind });
        }
    });
    notifyChange('structure');
    pump();
}

/** Explicit user cancel: stop the transfer, keep the row (and its bytes). */
export async function cancelDownload(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    const row = _index.get(key);
    if (!row) return;
    _cancelled.add(key);
    rememberRemoved(key);   // the mirror must not undo an explicit cancel
    clearRetry(key);
    _retryTries.delete(key);
    const controller = _controllers.get(key);
    if (controller) {
        _keepPartial.add(key);
        try { controller.abort(); } catch {  }
    }
    const bgTag = _bgTags.get(key) || row.bg_tag;
    if (bgTag) {
        _bgTags.delete(key);
        abortBackgroundDownload(bgTag).catch(() => {});
        clearBackgroundResult(bgTag).catch(() => {});
    }
    _queue = _queue.filter((item) => item.key !== key);
    upsert({ ...row, status: 'cancelled', bg_tag: '', retry: false, error: '', rate: 0, eta: 0, cancelled_at: Date.now() });
    await dbPut(ROWS, _index.get(key)).catch(() => {});
    _rate.delete(key);
    batchTaskTick();
    if (_inflight === 0 && _queue.length === 0) finishBatch();
}

/** Re-queue everything that did not finish (failed / cancelled / paused). */
export function retryAllFailed() {
    const rows = _rows.filter((row) => ['failed', 'waiting', 'cancelled', 'paused'].includes(row.status) && row.track);
    rows.forEach((row) => {
        _cancelled.delete(row.key);
        clearRetry(row.key);
        _retryTries.delete(row.key);
        enqueue({ key: row.key, track: row.track, kind: row.kind }, { pinned: !!row.pinned });
    });
    _paused = false;
    _pauseReason = '';
    persistPause();
    pump();
    return rows.length;
}

/**
 * Move the given keys to the front of the queue and protect them from eviction
 * and from the playlist mirror. The player calls this on every track change
 * with its queue, so what is playing (and next) downloads first.
 */
export function prioritise(keys = []) {
    const wanted = (keys || []).map((key) => String(key || '')).filter(Boolean);
    _keepKeys = new Set(wanted.slice(0, 20));
    if (!_queue.length || !wanted.length) return;
    const rank = new Map(wanted.map((key, index) => [key, index]));
    _queue = _queue
        .map((item, index) => ({ item, index }))
        .sort((a, b) => {
            const ra = rank.has(a.item.key) ? rank.get(a.item.key) : 1e6 + a.index;
            const rb = rank.has(b.item.key) ? rank.get(b.item.key) : 1e6 + b.index;
            return ra - rb;
        })
        .map((entry) => entry.item);
    pump();
}

// ── transfer ───────────────────────────────────────────────────────────────

/** Bytes/s over a ~2 s window, 0 until there is something to measure. */
function sampleRate(key, done) {
    const now = Date.now();
    const prev = _rate.get(key);
    if (!prev || now - prev.at > RATE_WINDOW_MS * 3) { _rate.set(key, { at: now, done, rate: 0 }); return 0; }
    const dt = (now - prev.at) / 1000;
    if (dt < 0.4) return prev.rate || 0;
    const instant = Math.max(0, (done - prev.done) / dt);
    const rate = prev.rate ? prev.rate * 0.6 + instant * 0.4 : instant;
    _rate.set(key, { at: now, done, rate });
    return rate;
}

/**
 * Per-chunk progress. Mutates the row in place (no row copy, no structure
 * notification) and repaints the view at most 4×/s per track.
 */
function tickProgress(key, done, total) {
    const row = _index.get(key);
    if (!row) return;
    const rate = sampleRate(key, done);
    row.bytes = done;
    if (total) row.bytes_total = total;
    row.rate = rate;
    row.eta = rate > 0 && row.bytes_total > done ? Math.round((row.bytes_total - done) / rate) : 0;
    const now = Date.now();
    if (now - (_lastProgress.get(key) || 0) < PROGRESS_MS) return;
    _lastProgress.set(key, now);
    notifyChange('progress', key);
    batchTaskTick();
    if (now - _lastStorageAt > STORAGE_MS) {
        refreshStorage().then((storage) => { if (storage) notifyChange('storage'); }).catch(() => {});
    }
}

async function runDownload({ key, track }) {
    const row = _index.get(key);
    if (!row || _cancelled.has(key)) return;
    // NAS first: a copy on the server restores the device without yt-dlp.
    const nas = nasSource(track);
    const src = nas || downloadSrc(track);
    if (!src) {
        markFailed(key, 'Brak adresu utworu');
        return;
    }
    const source = nas ? 'nas' : 'stream';
    if (row.source !== source) {
        row.source = source;
        dbPut(ROWS, row).catch(() => {});
    }
    const limit = await quotaExceeded();
    if (!limit && isWifiOnly() && !onWifi()) {
        // "Tylko Wi-Fi": hold the queue instead of burning mobile data.
        await pauseDownloads('wifi');
        return;
    }
    if (limit) {
        if (_cancelled.has(key)) return;
        const message = limit === 'cap'
            ? `Osiągnięto limit ${formatBytes(maxBytes())} na muzykę`
            : 'Brak miejsca na urządzeniu';
        upsert({ ...row, status: 'paused', error: message }, 'structure');
        dbPut(ROWS, _index.get(key)).catch(() => {});
        _paused = true;
        _pauseReason = limit;
        persistPause();
        if (!_quotaNotified) {
            _quotaNotified = true;
            notify({
                kind: 'warning',
                title: 'Muzyka offline',
                message: limit === 'cap'
                    ? `${message}. Zmień limit w Ustawieniach, aby pobierać dalej.`
                    : 'Pamięć urządzenia prawie pełna — pobieranie wstrzymane. Usuń coś w „Pobrane”.',
            });
        }
        notifyChange('structure');
        return;
    }
    if (_cancelled.has(key)) return;

    upsert({ ...row, status: 'downloading', error: '', rate: 0, eta: 0 });
    dbPut(ROWS, _index.get(key)).catch(() => {});
    ensureTask();
    _lastProgress.delete(key);
    _rate.delete(key);
    const controller = new AbortController();
    const runId = Symbol(key);
    _controllers.set(key, controller);
    _runIds.set(key, runId);
    try {
        let blob = null;
        let type = 'audio/mpeg';
        let fromBackground = false;
        let bgTag = null;
        if (canBackgroundTransfer(row)) {
            bgTag = await startBackgroundDownload({
                app: 'music',
                url: src,
                idb: DB_NAME,
                store: BLOBS,
                key,
                type,
                title: `EthOS Music — ${track.title || 'Utwór'}`,
            });
        }
        if (bgTag) {
            _bgTags.set(key, bgTag);
            const started = _index.get(key);
            if (!started) {
                await abortBackgroundDownload(bgTag);
                _bgTags.delete(key);
                return;
            }
            upsert({ ...started, bg_tag: bgTag });
            await dbPut(ROWS, _index.get(key)).catch(() => {});
            const result = await waitBackgroundDownload(bgTag, ({ downloaded, total }) => {
                if (_cancelled.has(key)) return;
                tickProgress(key, downloaded, total);
            });
            await clearBackgroundResult(bgTag);
            _bgTags.delete(key);
            bgTag = null;
            const current = _index.get(key);
            if (current) {
                upsert({ ...current, bg_tag: '' });
                await dbPut(ROWS, _index.get(key)).catch(() => {});
            }
            if (_cancelled.has(key)) return;
            if (result.ok) {

                const stored = await dbGet(BLOBS, key).catch(() => null);
                if (stored?.audio) {
                    blob = stored.audio;
                    type = stored.type || type;
                    fromBackground = true;
                } else {

                    _bgFailed.add(key);
                }
            } else {

                _bgFailed.add(key);
                logWarn('Music background download fell back', `${key}: ${result.error || ''}`);
            }
        }
        if (!fromBackground) {
            const fetched = await downloadAudio(key, src, controller.signal, (done, total) => {
                if (_cancelled.has(key)) return;
                tickProgress(key, done, total);
            });
            blob = fetched.blob;
            type = fetched.type;
        }
        if (_cancelled.has(key)) return;

        const savedSize = await audio.save(key, blob);
        if (savedSize) {
            _audioMode = 'opfs';
            // The audio lives in OPFS now; keep the IndexedDB record only for
            // the cover that `storeCover` writes a moment later.
            if (fromBackground) await dbPut(BLOBS, { key, audio: null, thumb: null, type }).catch(() => {});
        } else if (!fromBackground) {
            await dbPut(BLOBS, { key, audio: blob, thumb: null, type });
        }
        if (_cancelled.has(key)) return;
        clearRetry(key);
        _retryTries.delete(key);
        const done = upsert({
            ..._index.get(key),
            status: 'done',
            bytes: blob.size,
            bytes_total: blob.size,
            parts: [],
            error: '',
            rate: 0,
            eta: 0,
            verified: true,
            completed_at: Date.now(),
        });
        await dbPut(ROWS, done);
        writeDownloadCount();
        batchTaskTick();
        logInfo('Music download stored', `${key} ${blob.size} B`);
        storeCover(key, track).catch(() => {});
        await refreshStorage();
        notifyChange('storage');
    } catch (error) {
        if (error?.name === 'AbortError' || _cancelled.has(key)) {
            logInfo('Music download cancelled', key);
            return;
        }
        const quota = error?.name === 'QuotaExceededError';
        if (quota) {
            await pauseDownloads('quota');
            upsert({ ..._index.get(key), status: 'paused', error: 'Brak miejsca na urządzeniu' });
            notify({
                kind: 'warning',
                title: 'Muzyka offline',
                message: 'Pamięć urządzenia prawie pełna — pobieranie wstrzymane.',
            });
        } else if (isTransient(error)) {
            scheduleRetry(key);
        } else {
            markFailed(key, error?.detail || error?.message || 'Pobieranie nie powiodło się');
        }
        await dbPut(ROWS, _index.get(key)).catch(() => {});
        logError('Music download failed', `${key}: ${error?.detail || error?.message || error}`);
    } finally {
        if (_runIds.get(key) === runId) {
            _runIds.delete(key);
            _controllers.delete(key);
        }
        _rate.delete(key);
    }
    batchTaskTick();
    notifyChange('structure');
}

function markFailed(key, message) {
    const row = _index.get(key);
    if (!row) return;
    clearRetry(key);
    _retryTries.delete(key);
    upsert({ ...row, status: 'failed', retry: false, error: message, rate: 0, eta: 0 });
    dbPut(ROWS, _index.get(key)).catch(() => {});
    batchTaskTick();
}

/** Covers are cosmetic: fetched after the track is usable, never in a slot.
 * Remote art (YouTube/podcast CDNs) has no CORS headers, so it goes through the
 * NAS image proxy — otherwise the cover is silently lost for offline use. */
async function storeCover(key, track) {
    const art = artUrl(track);
    if (!art) return;
    try {
        const res = art.startsWith('/')
            ? await apiFetch(art)
            : await apiFetch(`/api/music/thumb?url=${encodeURIComponent(art)}`);
        if (!res.ok) return;
        const thumb = await res.blob();
        if (thumb.size > 5 * 1024 * 1024) return;
        // The audio may live in OPFS, so this record can legitimately be missing.
        const record = (await dbGet(BLOBS, key).catch(() => null)) || { key, audio: null, thumb: null, type: '' };
        await dbPut(BLOBS, { ...record, thumb });
        const row = _index.get(key);
        if (row) upsert({ ...row, has_thumb: true }, 'progress', key);
    } catch {  }
}

const PART_SUFFIX = '#part:';

function partKey(key, index) { return `${key}${PART_SUFFIX}${index}`; }

/** `<total>` from `Content-Range: bytes 100-199/4000000`. */
function contentRangeTotal(header) {
    const match = /^bytes\s+\d+-\d+\/(\d+)$/i.exec(String(header || '').trim());
    return match ? Number(match[1]) || 0 : 0;
}

/** Recorded parts that are still in IndexedDB and still contiguous (0..n-1). */
async function usableParts(key, recorded) {
    const list = Array.isArray(recorded) ? recorded : [];
    const out = [];
    for (const entry of list) {
        const index = Number(entry?.index);
        const bytes = Number(entry?.bytes);
        if (index !== out.length || !(bytes > 0)) break;
        let record = null;
        try { record = await dbGet(BLOBS, partKey(key, index)); } catch { record = null; }
        if (!record?.audio) break;
        out.push({ index, bytes });
    }
    return out;
}

async function discardParts(key, parts) {
    for (const part of (Array.isArray(parts) ? parts : [])) {
        try { await dbDel(BLOBS, partKey(key, Number(part.index))); } catch {  }
    }
}

/** Concatenate the stored parts plus the freshly fetched tail into one blob. */
async function assembleAudio(key, parts, tail, type) {
    const blobs = [];
    for (const part of parts) {
        let record = null;
        try { record = await dbGet(BLOBS, partKey(key, part.index)); } catch { record = null; }
        if (record?.audio) blobs.push(record.audio);
    }
    if (tail) blobs.push(tail);
    return new Blob(blobs, { type });
}

/** Remember the bytes that did arrive, so the retry resumes exactly there. */
async function keepPartial(key, parts, blob, bytes, total, type) {
    const index = parts.length;
    await dbPut(BLOBS, { key: partKey(key, index), audio: blob, thumb: null, type });
    const next = [...parts, { index, bytes }];
    const row = _index.get(key);
    if (row) {
        upsert({
            ...row,
            parts: next,
            bytes: next.reduce((sum, part) => sum + part.bytes, 0),
            bytes_total: total || row.bytes_total || 0,
        });
        await dbPut(ROWS, _index.get(key));
    }
    return next;
}

/**
 * Download one track, resuming from the bytes already on disk. Up to three
 * attempts while progress is being made; a server that ignores `Range`
 * (or answers `416`) restarts the track cleanly.
 */
async function downloadAudio(key, src, signal, onProgress) {
    let parts = await usableParts(key, _index.get(key)?.parts);
    let lastError = null;
    let best = parts.reduce((sum, part) => sum + part.bytes, 0);
    for (let attempt = 0; attempt < 3; attempt += 1) {
        if (_cancelled.has(key)) throw new DOMException('Aborted', 'AbortError');
        const offset = parts.reduce((sum, part) => sum + part.bytes, 0);
        let result;
        try {
            result = await fetchBlob(src, onProgress, signal, offset);
        } catch (error) {
            if (error?.name === 'AbortError' || _cancelled.has(key)) {
                // A user cancel keeps what already arrived, so resuming asks for
                // `Range: bytes=<done>-` instead of restarting the track.
                if (error?.partial && error.partialBytes > 0 && _keepPartial.has(key)) {
                    try {
                        parts = await keepPartial(key, parts, error.partial, error.partialBytes,
                            error.total, error.type || 'audio/mpeg');
                    } catch (storeError) {
                        logWarn('Music partial not saved', `${key}: ${storeError}`);
                    }
                    _keepPartial.delete(key);
                }
                throw error;
            }
            if (offset > 0 && Number(error?.status) === 416) {

                await discardParts(key, parts);
                parts = [];
                lastError = error;
                continue;
            }
            if (error?.partial && error.partialBytes > 0) {
                try {
                    parts = await keepPartial(key, parts, error.partial, error.partialBytes,
                        error.total, error.type || 'audio/mpeg');
                } catch (storeError) {
                    logWarn('Music partial not saved', `${key}: ${storeError}`);
                }
            }
            lastError = error;
            const moved = parts.reduce((sum, part) => sum + part.bytes, 0);
            if (moved <= best) throw error;
            best = moved;
            continue;
        }
        if (offset > 0 && !result.ranged) {

            await discardParts(key, parts);
            parts = [];
        }
        const written = offset > 0 && result.ranged ? offset + result.blob.size : result.blob.size;
        if (result.total && written < result.total) {

            parts = await keepPartial(key, parts, result.blob, result.blob.size,
                result.total, result.type);
            lastError = new Error('Przerwane pobieranie — wznawiam');
            best = parts.reduce((sum, part) => sum + part.bytes, 0);
            continue;
        }
        const blob = await assembleAudio(key, parts, result.blob, result.type);
        await discardParts(key, parts);
        return { blob, type: result.type, total: result.total };
    }
    throw lastError || new Error('Pobieranie nie powiodło się');
}

/**
 * Fetch audio from `offset` onwards. Both proxies (`/api/music/stream` and
 * `/api/music/episode-audio`) forward `Range`, so a 206 body starts exactly
 * where the stored parts end.
 */
async function fetchBlob(src, onProgress, signal, offset = 0) {
    const res = await apiFetch(src, {
        signal,
        ...(offset > 0 ? { headers: { Range: `bytes=${offset}-` } } : {}),
    });
    if (!res.ok) {
        let detail = '';
        try {
            const payload = await res.clone().json();
            detail = payload?.detail || payload?.error || '';
        } catch {  }
        const error = new Error(detail || `HTTP ${res.status}`);
        error.status = res.status;
        throw error;
    }
    const type = (res.headers.get('content-type') || 'audio/mpeg').split(';')[0];
    const ranged = res.status === 206;
    let total = ranged ? contentRangeTotal(res.headers.get('content-range')) : 0;
    if (!total) {
        const length = Number(res.headers.get('content-length')) || 0;
        if (length) total = ranged ? length + offset : length;
    }
    const chunks = [];
    let done = 0;
    try {
        if (res.body?.getReader) {
            const reader = res.body.getReader();
            for (;;) {
                const { value, done: finished } = await reader.read();
                if (finished) break;
                if (value) {
                    chunks.push(value);
                    done += value.length;
                    onProgress(offset + done, total);
                }
            }
        } else {
            const buffer = await res.arrayBuffer();
            chunks.push(new Uint8Array(buffer));
            done = buffer.byteLength;
            onProgress(offset + done, total || offset + done);
        }
    } catch (error) {

        try {
            if (chunks.length) {
                error.partial = new Blob(chunks, { type });
                error.partialBytes = done;
            }
        } catch {  }
        error.type = type;
        error.total = total;
        throw error;
    }
    return { blob: new Blob(chunks, { type }), type, total, ranged };
}

// ── batch task (the shared progress panel) ─────────────────────────────────

function ensureTaskHost() {
    // Lives on <body> so switching views never drops a running batch; a slim strip
    // above the bottom bar replaces the desktop floating panel on the phone.
    let host = document.getElementById('mu-dl-task');
    if (!host) {
        host = document.createElement('div');
        host.id = 'mu-dl-task';
        host.className = 'mu-dl-task';
        document.body.appendChild(host);
    }
    return host;
}

function ensureTask() {
    if (_task) return;
    // Phone pages show progress per row (Downloads view); the shared task strip is
    // desktop chrome and would float over the list, so it is skipped there.
    if (typeof window !== 'undefined' && window.__ethosProgressNoPanel) return;
    _batchKeys = new Set(_rows.filter((row) => ACTIVE.has(row.status)).map((row) => row.key));
    if (!_batchKeys.size) return;
    // Inline host: the phone renders the batch above its download list instead of
    // the desktop floating panel (progress.js is told not to mount it here).
    _task = startTask({
        appId: 'music',
        title: 'Muzyka na urządzeniu',
        detail: 'Pobieranie',
        testIdPrefix: 'music-download',
        retry: () => { retryAllFailed(); },
        host: ensureTaskHost(),
    });
    batchTaskTick();
}

/** Bytes and items of *this* batch — never the whole history of downloads. */
function batchTaskTick() {
    if (!_task) return;
    let done = 0;
    let bytesDone = 0;
    let bytesTotal = 0;
    let rate = 0;
    for (const key of _batchKeys) {
        const row = _index.get(key);
        if (!row) continue;
        const total = Number(row.bytes_total) || Number(row.bytes) || 0;
        if (row.status === 'done') {
            done += 1;
            bytesDone += total;
            bytesTotal += total;
            continue;
        }
        if (!ACTIVE.has(row.status) && row.status !== 'paused') continue;
        bytesDone += Number(row.bytes) || 0;
        bytesTotal += total;
        if (row.status === 'downloading') rate += Number(row.rate) || 0;
    }
    const percent = bytesTotal > 0
        ? Math.min(99.5, (bytesDone / bytesTotal) * 100)
        : (_batchKeys.size ? Math.min(99.5, (done / _batchKeys.size) * 100) : null);
    const remaining = bytesTotal > bytesDone && rate > 0 ? Math.round((bytesTotal - bytesDone) / rate) : 0;
    const parts = [`${done}/${_batchKeys.size}`];
    if (rate > 0) parts.push(`${formatBytes(rate)}/s`);
    if (remaining > 0) parts.push(`~${remaining < 90 ? `${remaining} s` : `${Math.round(remaining / 60)} min`}`);
    _task.update({
        bytesDone,
        bytesTotal,
        percent,
        detail: _paused ? `Wstrzymane · ${parts.join(' · ')}` : parts.join(' · '),
    });
}

function finishBatch() {
    if (!_task) return;
    const rows = [..._batchKeys].map((key) => _index.get(key)).filter(Boolean);
    const failed = rows.filter((row) => row.status === 'failed' || (row.status === 'waiting' && row.retry));
    const left = rows.filter((row) => ACTIVE.has(row.status) || row.status === 'paused');
    if (left.length) {
        // Paused or waiting on the network: the work is not done, keep the row.
        batchTaskTick();
        return;
    }
    if (failed.length) {
        _task.finish('failed', {
            detail: `${failed.length} ${failed.length === 1 ? 'utwór' : 'utworów'} nie pobrano — spróbuj ponownie`,
        });
    } else {
        _task.finish('done', { percent: 100, detail: 'Gotowe — gra bez sieci' });
    }
    _task = null;
    _batchKeys.clear();
}

function markBackgroundFailed(key) {
    const row = _index.get(key);
    if (!row) return;
    _bgFailed.add(key);
    upsert({ ...row, status: 'waiting', bg_tag: '', retry: true, error: 'Przerwane — ponawiam…' });
    dbPut(ROWS, _index.get(key)).catch(() => {});
    batchTaskTick();
    scheduleRetry(key);
}

/** Follow a Background Fetch that survived a reload or an app switch. */
function resumeBackgroundRow(row) {
    if (_bgWatchers.has(row.key) || !row.bg_tag) return;
    const tag = row.bg_tag;
    const run = (async () => {
        const result = await waitBackgroundDownload(tag, ({ downloaded, total }) => {
            if (!_index.get(row.key)) return;
            tickProgress(row.key, downloaded, total);
        });
        await clearBackgroundResult(tag);
        const current = _index.get(row.key);
        if (!current) return;
        if (!result.ok) {
            _bgFailed.add(row.key);
            markBackgroundFailed(row.key);
            return;
        }
        const stored = await dbGet(BLOBS, row.key).catch(() => null);
        if (!stored?.audio) {
            _bgFailed.add(row.key);
            markBackgroundFailed(row.key);
            return;
        }
        const done = upsert({
            ..._index.get(row.key),
            status: 'done',
            bytes: stored.audio.size,
            bytes_total: stored.audio.size,
            parts: [],
            error: '',
            bg_tag: '',
            rate: 0,
            eta: 0,
            verified: true,
            completed_at: Date.now(),
        });
        await dbPut(ROWS, done);
        batchTaskTick();
        logInfo('Music download stored', `${row.key} ${stored.audio.size} B`);
        storeCover(row.key, current.track).catch(() => {});
        await refreshStorage();
        notifyChange('structure');
    })().catch((error) => {
        logWarn('Music background download reattach failed', `${row.key}: ${error?.message || error}`);
        _bgFailed.add(row.key);
        markBackgroundFailed(row.key);
    }).finally(() => { _bgWatchers.delete(row.key); });
    _bgWatchers.set(row.key, run);
}

/**
 * A finished row whose blob vanished (evicted storage, cleared site data,
 * interrupted commit) would be unusable offline. Re-queue it; each row is only
 * checked once (until the next successful download).
 */
async function sweepOrphans() {
    let checked = 0;
    let requeued = 0;
    for (const row of _rows.slice()) {
        if (checked >= ORPHAN_CHECKS) break;
        if (row.status !== 'done' || row.verified === true || !row.track) continue;
        checked += 1;
        if (await hasAudio(row.key)) continue;
        requeued += 1;
        enqueue({ key: row.key, track: row.track, kind: row.kind }, { pinned: !!row.pinned });
    }
    if (requeued) {
        logWarn('Music downloads missing audio re-queued', `${requeued} rows`);
        pump();
    }
}

export async function deleteDownload(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    await removeRow(key);
}

async function removeRow(key, { silent = false } = {}) {

    _cancelled.add(key);
    rememberRemoved(key);
    _keepPartial.delete(key);
    clearRetry(key);
    _retryTries.delete(key);
    const controller = _controllers.get(key);
    if (controller) {
        try { controller.abort(); } catch {  }
    }
    const bgTag = _bgTags.get(key) || _index.get(key)?.bg_tag;
    if (bgTag) {
        _bgTags.delete(key);
        abortBackgroundDownload(bgTag).catch(() => {});
        clearBackgroundResult(bgTag).catch(() => {});
    }
    _bgFailed.delete(key);
    _queue = _queue.filter((item) => item.key !== key);
    _rate.delete(key);
    const index = _rows.findIndex((row) => row.key === key);
    if (index < 0) return;
    const [removed] = _rows.splice(index, 1);
    reindex();
    try { await dbDel(ROWS, key); } catch {  }
    try { await discardParts(key, removed?.parts); } catch {  }
    try { await dbDel(BLOBS, key); } catch {  }
    try { await audio.del(key); } catch {  }
    for (const cacheKey of [key, `thumb:${key}`]) {
        const url = _urls.get(cacheKey);
        if (url) { try { URL.revokeObjectURL(url); } catch {  } _urls.delete(cacheKey); }
    }
    _urlOrder = _urlOrder.filter((entry) => entry !== key);
    _thumbOrder = _thumbOrder.filter((entry) => entry !== key);
    if (_task && _batchKeys.delete(key)) batchTaskTick();
    if (!silent) {
        notifyChange('structure');
        await refreshStorage();
        notifyChange('storage');
    }
}

export function retryDownload(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    const row = _index.get(key);
    if (!row?.track) return;
    clearRetry(key);
    _retryTries.delete(key);
    enqueue({ key, track: row.track, kind: row.kind }, { pinned: !!row.pinned });
    _paused = false;
    _pauseReason = '';
    persistPause();
    pump();
}

export async function clearAll() {
    for (const row of _rows.slice()) await removeRow(row.key, { silent: true });
    _rows = [];
    reindex();
    _batchKeys.clear();
    notifyChange('structure');
    await refreshStorage();
    notifyChange('storage');
}

export async function saveLibraryState(state) {
    try { await dbPut(META, { k: STATE_KEY, state, savedAt: Date.now() }); } catch {  }
}

export async function loadLibraryState() {
    try {
        const row = await dbGet(META, STATE_KEY);
        return row?.state || null;
    } catch {
        return null;
    }
}

export async function savePosition(trackOrKey, seconds) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    try { await dbPut(META, { k: POSITION_PREFIX + key, pos: Number(seconds) || 0, at: Date.now() }); } catch {  }
}

export async function loadPosition(trackOrKey) {
    const key = typeof trackOrKey === 'string' ? trackOrKey : tkey(trackOrKey);
    try {
        const row = await dbGet(META, POSITION_PREFIX + key);
        return Number(row?.pos) || 0;
    } catch {
        return 0;
    }
}
