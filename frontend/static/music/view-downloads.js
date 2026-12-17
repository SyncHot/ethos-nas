// EthOS Music PWA — Downloads view, maintenance and device storage.
// Split 1:1 out of music.js; behaviour is unchanged.

import { engine } from './player.js';
import { json, fmtBytes, artUrl } from './api.js';
import * as offline from './offline.js';
import { els, emptyHtml, esc, hydrateCovers, openSheet, sheetButton, toast } from './dom.js';
import { openDownloadMenu } from './menus.js';
import { go, renderView } from './nav.js';
import { setQueueContext } from './playback.js';
import { openPlayer } from './player-ui.js';
import { apiPost, store, ui } from './state.js';
import { renderSettings } from './view-settings.js';

export const DL_FILTERS = [
    { id: 'all', label: 'All' },
    { id: 'queue', label: 'Queue' },
    { id: 'failed', label: 'Errors' },
    { id: 'pinned', label: 'Pinned' },
];

export const DL_ACTIVE = new Set(['queued', 'downloading', 'waiting', 'paused']);

export function rowPercent(row) {
    const total = Number(row.bytes_total) || 0;
    const done = Number(row.bytes) || 0;
    if (!total) return null;
    return Math.max(0, Math.min(100, Math.round((done / total) * 100)));
}

export function fmtEta(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    if (!value) return '';
    return value < 90 ? `~${value} s` : `~${Math.round(value / 60)} min`;
}

export function badgeFor(row) {
    const percent = rowPercent(row);
    if (row.status === 'done') return { text: fmtBytes(row.bytes), cls: '' };
    if (row.status === 'downloading') return { text: percent == null ? 'downloading' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'paused') return { text: percent == null ? 'paused' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'queued') return { text: 'queued', cls: 'waiting' };
    if (row.status === 'waiting') return { text: row.retry ? 'retrying' : 'no space', cls: row.retry ? 'waiting' : 'failed' };
    if (row.status === 'cancelled') return { text: 'cancelled', cls: 'failed' };
    if (row.status === 'failed') return { text: 'error', cls: 'failed' };
    return null;
}

export function downloadSub(row) {
    const parts = [];
    if (row.source === 'nas') parts.push('z NAS');
    if (row.track?.artist) parts.push(row.track.artist);
    if (row.pinned) parts.push('pinned');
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

export function downloadTotals(rows) {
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

export function downloadBarHtml(rows = offline.downloadsSnapshot()) {
    const sum = downloadTotals(rows);
    const paused = offline.isPaused();
    const parts = [`${sum.done}/${sum.total} on the device`];
    if (sum.bytesTotal > sum.bytes) parts.push(`${fmtBytes(sum.bytes)} of ${fmtBytes(sum.bytesTotal)}`);
    else if (sum.bytes) parts.push(fmtBytes(sum.bytes));
    if (sum.rate > 0) parts.push(`${fmtBytes(sum.rate)}/s`);
    if (sum.eta) parts.push(fmtEta(sum.eta));
    if (!sum.active && !sum.failed) parts.push('all done');
    const label = paused ? 'Resume' : 'Pause';
    return `
        <div class="mu-dlbar" data-dl-bar>
            <div class="mu-dlbar-main"><span data-dl-bar-text>${esc(parts.join(' · '))}</span></div>
            <div class="mu-dlbar-actions">
                ${sum.failed ? '<button type="button" class="mu-btn small" data-act="retry-failed">Retry</button>' : ''}
                ${sum.active || paused ? `<button type="button" class="mu-btn small" data-act="${paused ? 'resume-downloads' : 'pause-downloads'}">${label}</button>` : ''}
            </div>
        </div>`;
}

export function storagePercent() {
    const storage = offline.storageInfo();
    return storage?.quota ? Math.min(100, (storage.usage / storage.quota) * 100) : 0;
}

export function storageText() {
    const storage = offline.storageInfo();
    const music = `muzyka: ${fmtBytes(offline.totalBytes())}`;
    const where = storage ? `${fmtBytes(storage.usage)} of ${fmtBytes(storage.quota)} wykorzystane` : 'No storage data';
    const cap = offline.maxBytes();
    return `${where} · ${music}${cap ? ` · limit ${fmtBytes(cap)}` : ''}`;
}

export function pauseReasonText() {
    const reason = offline.pauseReason();
    if (reason === 'quota') return 'device storage almost full';
    if (reason === 'cap') return 'Settings limit reached';
    if (reason === 'wifi') return 'waiting for Wi-Fi (“Wi-Fi only” mode)';
    return 'manually';
}

export function renderDownloadRow(row) {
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
                <div class="mu-dl-line" data-dl-line ${showBar ? '' : 'hidden'} role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent == null ? 0 : percent}" aria-label="Download progress"><i data-dl-fill style="width:${percent == null ? 0 : percent}%"></i></div>
            </div>
            ${badge ? `<span class="mu-row-badge ${esc(badge.cls)}" data-dl-badge>${esc(badge.text)}</span>` : ''}
            <button type="button" class="mu-row-more" data-act="download-menu" data-key="${esc(row.key)}" aria-label="Download options">⋮</button>
        </div>`;
}

export function filterDownloads(rows) {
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

export function downloadListHtml(rows, all) {
    if (!rows.length) {
        if (!all.length) {
            return emptyHtml(navigator.onLine === false
                ? 'No downloaded tracks and you are offline. Go back online or add tracks to a playlist — they will download automatically.'
                : 'Nothing is downloaded yet. Playlist tracks download automatically.');
        }
        return emptyHtml('No downloads in this filter.');
    }
    return `<div class="mu-dl-list">${rows.map(renderDownloadRow).join('')}</div>`;
}

export const NAS_INDEX_MS = 60_000;

export let _nasIndexAt = 0;

export const DEVICE_STATE_MS = 5 * 60_000;

export let _deviceStateAt = 0;

export async function loadDeviceState() {
    try {
        const cfg = await json('/api/music/config');
        const count = Number(cfg.device_count) || 0;
        const changed = count !== (Number(ui.deviceCount) || 0);
        ui.deviceCount = count;
        if (changed && ui.view === 'downloads') renderDownloads();
    } catch { /* offline — the local marker is all we have */ }
}

export async function reportDeviceCount() {
    if (Date.now() - _deviceStateAt < DEVICE_STATE_MS) return;
    _deviceStateAt = Date.now();
    try {
        await apiPost('/api/music/device-state', { count: offline.stats().count });
    } catch { /* offline */ }
}

export async function loadNasIndex({ force = false } = {}) {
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

export function paintDownloadList() {
    const body = document.querySelector('[data-dl-list-body]');
    if (!body) return;
    const all = offline.downloadsSnapshot();
    body.innerHTML = downloadListHtml(filterDownloads(all), all);
    hydrateCovers(body);
}

export function renderDownloads() {
    const all = offline.downloadsSnapshot();
    const rows = filterDownloads(all);
    const done = all.filter((row) => row.status === 'done' && row.track);
    setQueueContext(done.map((row) => row.track));
    const paused = offline.isPaused();
    const stats = offline.stats();
    const offlineOnly = !!engine.offlineOnly;
    const filterChips = DL_FILTERS.map((filter) => `<button type="button" class="mu-chip${ui.dlFilter === filter.id ? ' active' : ''}" data-act="dl-filter" data-filter="${filter.id}" role="tab" aria-selected="${ui.dlFilter === filter.id}">${filter.label}</button>`).join('');
    const sortOptions = [['recent', 'Newest'], ['az', 'A–Z'], ['size', 'Size']]
        .map(([value, label]) => `<option value="${value}"${ui.dlSort === value ? ' selected' : ''}>${label}</option>`).join('');
    // A device that never agreed to mirroring (fresh install, or data cleared
    // including localStorage) is asked once instead of downloading everything.
    const lost = offline.needsMirrorDecision() || offline.downloadsLost();
    const hadBefore = Math.max(offline.lastKnownCount(), Number(ui.deviceCount) || 0);
    const statsRow = offline.stats();
    const persistNotice = !statsRow.persisted && (Number(statsRow.bytes) || 0) > 50 * 1024 * 1024
        && localStorage.getItem('ethos.music.persistNotice') !== '1';
    els.content.innerHTML = `
        <h1 class="mu-h1">Downloads</h1>
        ${lost ? `<div class="mu-settings-card" data-testid="dl-lost">
            <h3>${hadBefore ? 'Downloaded files went missing' : 'Download the playlists to this device?'}</h3>
            <p>${hadBefore
                ? `This account recently had ${hadBefore} tracks on the phone (clearing browser
                   data or reinstalling). Nothing was re-downloaded — choose what to do.`
                : 'Nothing is downloaded yet and automatic playlist downloading is on.'}</p>
            <div class="mu-dl-filters">
                <button type="button" class="mu-btn small" data-act="nas-restore">${hadBefore ? 'Play from NAS' : 'Download from NAS'}</button>
                <button type="button" class="mu-btn small" data-act="lost-again">Download from YouTube</button>
                <button type="button" class="mu-chip" data-act="mirror-off">Do not download to this device</button>
            </div>
        </div>` : ''}
        ${persistNotice ? `<p class="mu-dl-pause" data-testid="dl-persist-notice">
            The system may delete downloaded files when space is low — turn on persistent storage.
            <button type="button" class="mu-btn small" data-act="persist-request">Set persistent</button>
            <button type="button" class="mu-chip" data-act="dismiss-persist-notice">Hide</button>
        </p>` : ''}
        ${downloadBarHtml(all)}
        ${paused ? `<p class="mu-dl-pause">Downloads paused: ${esc(pauseReasonText())}.</p>` : ''}
        <div class="mu-inline-search">
            <input id="mu-dl-search" type="search" value="${esc(ui.dlQuery)}"
                   placeholder="Search in downloads…" aria-label="Search in downloads">
            <select id="mu-dl-sort" aria-label="Sort downloads">${sortOptions}</select>
        </div>
        <div class="mu-dl-filters" role="tablist" aria-label="Download filter">
            ${filterChips}
            <button type="button" class="mu-chip${offlineOnly ? ' active' : ''}" data-act="toggle-offline-only"
                    aria-pressed="${offlineOnly}">Device only</button>
            ${done.length ? '<button type="button" class="mu-chip play" data-act="play-downloads">▶ Play downloads</button>' : ''}
        </div>
        <div data-dl-list-body>${downloadListHtml(rows, all)}</div>
        <div class="mu-settings-card">
            <h3>Device storage</h3>
            <div class="mu-meter" data-storage-meter><i></i></div>
            <p data-storage-text>${esc(storageText())}</p>
            <p>${stats.count} tracks on the phone · downloads are fastest with the app open.</p>
            <p data-testid="dl-persist-state">Persistent storage: <strong>${statsRow.persisted ? 'yes' : 'no'}</strong>
                ${statsRow.persisted ? '' : '<button type="button" class="mu-btn small" data-act="persist-request">Set persistent</button>'}</p>
            <p>Clearing site data removes downloaded files — after that use “Check downloads” or
               “Play from NAS” (NAS files copy over without downloading from YouTube).</p>
        </div>
    `;
    patchStorageUi();
    hydrateCovers(els.content);
    loadNasIndex().catch(() => {});
    loadDeviceState().catch(() => {});
    reportDeviceCount().catch(() => {});
}

export function patchDownloads() {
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

export function patchDownloadBar() {
    const bar = document.querySelector('[data-dl-bar]');
    if (!bar) return;
    const fresh = document.createElement('div');
    fresh.innerHTML = downloadBarHtml();
    const next = fresh.firstElementChild;
    if (!next) return;
    bar.replaceWith(next);
}

export function patchStorageUi() {
    document.querySelectorAll('[data-storage-meter] i').forEach((el) => { el.style.width = `${storagePercent().toFixed(1)}%`; });
    document.querySelectorAll('[data-storage-text]').forEach((el) => { el.textContent = storageText(); });
}

export function verifyText() {
    const verify = ui.verify;
    if (!verify) return 'Downloads have not been checked on this device yet.';
    const when = new Date(verify.at).toLocaleString('pl-PL', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
    return verify.missing
        ? `Last check ${when}: ${verify.checked} files, ${verify.missing} to re-download.`
        : `Last check ${when}: ${verify.checked} files, all present.`;
}

export async function hydrateVerifyLine() {
    if (ui.verify) return;
    const stored = await offline.lastVerify().catch(() => null);
    if (!stored || ui.verify) return;
    ui.verify = stored;
    document.querySelectorAll('[data-verify-line]').forEach((el) => { el.textContent = verifyText(); });
}

export function renderMaintenance() {
    const rows = offline.orphans();
    const stats = offline.stats();
    const bytes = rows.reduce((sum, row) => sum + (Number(row.bytes) || 0), 0);
    els.content.innerHTML = `
        <button type="button" class="mu-icon-btn mu-back" data-act="back" aria-label="Back">←</button>
        <h1 class="mu-h1">Maintenance</h1>
        <p class="mu-muted">Tracks that dropped out of all playlists <strong>stay on the phone</strong>.
        Space is only freed here — nothing disappears on its own.</p>
        <div class="mu-settings-card">
            <p><strong>${rows.length}</strong> outside playlists · ${esc(fmtBytes(bytes))}</p>
            <p>Persistent: ${esc(stats.persisted ? 'yes' : 'no')} · store: ${esc(stats.store === 'opfs' ? 'OPFS' : 'IndexedDB')} · files: ${stats.count}</p>
            <p data-verify-line>${esc(verifyText())}</p>
            <div class="mu-row-actions">
                <button type="button" class="mu-btn small" data-act="verify-downloads">Check downloads</button>
                ${rows.length ? '<button type="button" class="mu-btn small danger" data-act="orphans-clear">Remove all orphans</button>' : ''}
            </div>
        </div>
        ${rows.length ? `<div class="mu-dl-list">${rows.map((row) => `
            <div class="mu-row idle-hidden" data-act="play-download" data-key="${esc(row.key)}" role="button" tabindex="0">
                ${artUrl(row.track) ? `<img class="mu-row-art" src="${esc(artUrl(row.track))}" data-cover-key="${esc(row.key)}" alt="" loading="lazy">` : '<span class="mu-row-art" aria-hidden="true"></span>'}
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(row.track?.title || row.key)}</div>
                    <div class="mu-row-sub">${esc(row.track?.artist || '')}${row.pinned ? ' · pinned' : ''} · ${esc(fmtBytes(row.bytes))}</div>
                </div>
                <button type="button" class="mu-row-more" data-act="orphan-keep" data-key="${esc(row.key)}" aria-label="Keep permanently">🔒</button>
                <button type="button" class="mu-row-more" data-act="orphan-delete" data-key="${esc(row.key)}" aria-label="Remove from device">🗑</button>
            </div>`).join('')}</div>`
            : emptyHtml('Nothing is waiting for a decision — all downloads are in playlists.')}
    `;
    hydrateCovers(els.content);
    hydrateVerifyLine().catch(() => {});
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "verify-downloads": async (_target, _act, _key) => {
        // Refresh the NAS index first: a missing file should come back from the
        // server copies, not from YouTube (the index is cached for a minute).
        const nasCount = await loadNasIndex({ force: true });
        const verify = await offline.verifyAll();
        ui.verify = { at: Date.now(), ...verify };
        const fromNas = nasCount > 0 && verify.missing > 0;
        toast(verify.missing
            ? `Checked ${verify.checked} files — playing ${verify.missing}${fromNas ? ' (from NAS first)' : ''}`
            : `Checked: ${verify.checked} files, all present`, verify.missing ? 'warning' : 'info');
        if (ui.view === 'settings' || ui.view === 'maintenance') renderView();
        return;

    },
    "nas-restore": async (_target, _act, _key) => {
        // Restore the device from the NAS copies: no YouTube traffic at all.
        await loadNasIndex({ force: true });
        offline.acknowledgeMirror();
        offline.acknowledgeLost();
        offline.setAutoDownload(true);
        await offline.syncPlaylists(store.playlists);
        toast('Playing downloads from the NAS — files are copying from the server');
        reportDeviceCount().catch(() => {});
        renderView();
        return;

    },
    "lost-again": async (_target, _act, _key) => {
        offline.acknowledgeMirror();
        offline.acknowledgeLost();
        offline.setAutoDownload(true);
        await offline.syncPlaylists(store.playlists);
        toast('Downloading the playlists again');
        reportDeviceCount().catch(() => {});
        renderView();
        return;

    },
    "mirror-off": async (_target, _act, _key) => {
        offline.setAutoDownload(false);
        offline.acknowledgeLost();
        toast('Automatic downloading is off — turn it on in Settings');
        renderView();
        return;

    },
    "persist-request": async (_target, _act, _key) => {
        const ok = await offline.requestPersist();
        localStorage.setItem('ethos.music.persistNotice', '1');
        toast(ok
            ? 'Persistent storage on — the system will not delete downloaded files'
            : 'The browser has not agreed yet — try after adding the app to your home screen',
        ok ? 'success' : 'warning');
        renderView();
        return;

    },
    "dismiss-persist-notice": async (_target, _act, _key) => {
        try { localStorage.setItem('ethos.music.persistNotice', '1'); } catch { /* private mode */ }
        renderView();
        return;

    },
    "orphan-keep": async (_target, _act, key) => {
        await offline.pinRow(key);
        toast('Will stay on the phone permanently');
        renderMaintenance();
        return;

    },
    "orphan-delete": async (_target, _act, key) => {
        await offline.deleteRows([key]);
        toast('Removed from the device');
        renderMaintenance();
        return;

    },
    "orphans-clear": async (_target, _act, _key) => {
        const count = offline.orphans().length;
        openSheet(`Remove ${count} tracks?`, [
            sheetButton('Yes, remove and free space', async () => {
                const removed = await offline.deleteRows(offline.orphans().map((row) => row.key));
                toast(`Removed ${removed} tracks`);
                renderMaintenance();
            }),
            sheetButton('Cancel', () => {}),
        ]);
        return;

    },
    "play-download": async (_target, act, key) => {
        const row = offline.rowFor(key);
        if (act === 'download-menu') { openDownloadMenu(key); return; }
        if (row?.status === 'done') { engine.playQueue([row.track]); openPlayer(); return; }
        const percent = row ? rowPercent(row) : null;
        toast(row && row.status !== 'queued'
            ? `Downloading: ${percent == null ? 'in progress' : `${percent}%`} — open ⋮ to pause`
            : 'The track is not downloaded yet', 'warning');
        return;

    },
    "download-menu": async (_target, act, key) => {
        const row = offline.rowFor(key);
        if (act === 'download-menu') { openDownloadMenu(key); return; }
        if (row?.status === 'done') { engine.playQueue([row.track]); openPlayer(); return; }
        const percent = row ? rowPercent(row) : null;
        toast(row && row.status !== 'queued'
            ? `Downloading: ${percent == null ? 'in progress' : `${percent}%`} — open ⋮ to pause`
            : 'The track is not downloaded yet', 'warning');
        return;

    },
    "dl-filter": async (target, _act, _key) => { ui.dlFilter = target.dataset.filter || 'all'; renderDownloads(); return;
    },
    "play-downloads": async (_target, _act, _key) => {
        const tracks = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track).map((row) => row.track);
        if (!tracks.length) { toast('No downloaded tracks', 'warning'); return; }
        setQueueContext(tracks);
        engine.playQueue(tracks);
        openPlayer();
        return;

    },
    "pause-downloads": async (_target, _act, _key) => { await offline.pauseDownloads('manual'); renderDownloads(); toast('Downloads paused'); return;
    },
    "retry-failed": async (_target, _act, _key) => {
        const count = offline.retryAllFailed();
        toast(count ? `Retrying ${count} downloads` : 'Nothing to retry');
        return;

    },
    "resume-downloads": async (_target, _act, _key) => { await offline.resumeDownloads(); renderDownloads(); toast('Downloads resumed'); return;
    },
    "open-downloads": async (_target, _act, _key) => { go('downloads'); return;
    },
    "clear-downloads": async (_target, _act, _key) => {
        openSheet('Clear downloads?', [
            sheetButton('Yes, remove everything', async () => {
                await offline.clearAll();
                toast('Downloads removed');
                renderSettings();
            }),
            sheetButton('Cancel', () => {}),
        ]);
        return;

    },
};
