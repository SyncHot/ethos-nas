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
    { id: 'all', label: 'Wszystko' },
    { id: 'queue', label: 'Kolejka' },
    { id: 'failed', label: 'Błędy' },
    { id: 'pinned', label: 'Przypięte' },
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
    if (row.status === 'downloading') return { text: percent == null ? 'pobieranie' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'paused') return { text: percent == null ? 'wstrzymane' : `${percent}%`, cls: 'waiting' };
    if (row.status === 'queued') return { text: 'w kolejce', cls: 'waiting' };
    if (row.status === 'waiting') return { text: row.retry ? 'ponawiam' : 'brak miejsca', cls: row.retry ? 'waiting' : 'failed' };
    if (row.status === 'cancelled') return { text: 'anulowano', cls: 'failed' };
    if (row.status === 'failed') return { text: 'błąd', cls: 'failed' };
    return null;
}

export function downloadSub(row) {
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

export function storagePercent() {
    const storage = offline.storageInfo();
    return storage?.quota ? Math.min(100, (storage.usage / storage.quota) * 100) : 0;
}

export function storageText() {
    const storage = offline.storageInfo();
    const music = `muzyka: ${fmtBytes(offline.totalBytes())}`;
    const where = storage ? `${fmtBytes(storage.usage)} z ${fmtBytes(storage.quota)} wykorzystane` : 'Brak danych o pamięci';
    const cap = offline.maxBytes();
    return `${where} · ${music}${cap ? ` · limit ${fmtBytes(cap)}` : ''}`;
}

export function pauseReasonText() {
    const reason = offline.pauseReason();
    if (reason === 'quota') return 'pamięć urządzenia prawie pełna';
    if (reason === 'cap') return 'osiągnięto limit z Ustawień';
    if (reason === 'wifi') return 'czekam na Wi-Fi (tryb „tylko Wi-Fi”)';
    return 'ręcznie';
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
                <div class="mu-dl-line" data-dl-line ${showBar ? '' : 'hidden'} role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent == null ? 0 : percent}" aria-label="Postęp pobierania"><i data-dl-fill style="width:${percent == null ? 0 : percent}%"></i></div>
            </div>
            ${badge ? `<span class="mu-row-badge ${esc(badge.cls)}" data-dl-badge>${esc(badge.text)}</span>` : ''}
            <button type="button" class="mu-row-more" data-act="download-menu" data-key="${esc(row.key)}" aria-label="Opcje pobrania">⋮</button>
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
                ? 'Brak pobranych utworów, a jesteś offline. Wróć do sieci albo dodaj utwory do playlisty — pobiorą się automatycznie.'
                : 'Nic nie jest jeszcze pobrane. Utwory z playlist pobierają się automatycznie.');
        }
        return emptyHtml('Brak pobrań w tym filtrze.');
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
    if (!verify) return 'Pobrane nie było jeszcze sprawdzane na tym urządzeniu.';
    const when = new Date(verify.at).toLocaleString('pl-PL', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
    return verify.missing
        ? `Ostatnie sprawdzenie ${when}: ${verify.checked} plików, ${verify.missing} do ponownego pobrania.`
        : `Ostatnie sprawdzenie ${when}: ${verify.checked} plików, wszystko na miejscu.`;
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
            ? `Sprawdzono ${verify.checked} plików — ${verify.missing} odtwarzam${fromNas ? ' (najpierw z NAS)' : ''}`
            : `Sprawdzone: ${verify.checked} plików, wszystko na miejscu`, verify.missing ? 'warning' : 'info');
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
        toast('Odtwarzam pobrane z NAS — pliki kopiują się z serwera');
        reportDeviceCount().catch(() => {});
        renderView();
        return;
    
    },
    "lost-again": async (_target, _act, _key) => {
        offline.acknowledgeMirror();
        offline.acknowledgeLost();
        offline.setAutoDownload(true);
        await offline.syncPlaylists(store.playlists);
        toast('Pobieram playlisty od nowa');
        reportDeviceCount().catch(() => {});
        renderView();
        return;
    
    },
    "mirror-off": async (_target, _act, _key) => {
        offline.setAutoDownload(false);
        offline.acknowledgeLost();
        toast('Automatyczne pobieranie wyłączone — włącz je w Ustawieniach');
        renderView();
        return;
    
    },
    "persist-request": async (_target, _act, _key) => {
        const ok = await offline.requestPersist();
        localStorage.setItem('ethos.music.persistNotice', '1');
        toast(ok
            ? 'Trwałe przechowywanie włączone — system nie usunie pobranych plików'
            : 'Przeglądarka nie zgodziła się jeszcze — spróbuj po dodaniu aplikacji do ekranu głównego',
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
        toast('Zostanie na telefonie na stałe');
        renderMaintenance();
        return;
    
    },
    "orphan-delete": async (_target, _act, key) => {
        await offline.deleteRows([key]);
        toast('Usunięto z urządzenia');
        renderMaintenance();
        return;
    
    },
    "orphans-clear": async (_target, _act, _key) => {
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
    
    },
    "play-download": async (_target, act, key) => {
        const row = offline.rowFor(key);
        if (act === 'download-menu') { openDownloadMenu(key); return; }
        if (row?.status === 'done') { engine.playQueue([row.track]); openPlayer(); return; }
        const percent = row ? rowPercent(row) : null;
        toast(row && row.status !== 'queued'
            ? `Pobieranie: ${percent == null ? 'w toku' : `${percent}%`} — otwórz ⋮, aby wstrzymać`
            : 'Utwór nie jest jeszcze pobrany', 'warning');
        return;
    
    },
    "download-menu": async (_target, act, key) => {
        const row = offline.rowFor(key);
        if (act === 'download-menu') { openDownloadMenu(key); return; }
        if (row?.status === 'done') { engine.playQueue([row.track]); openPlayer(); return; }
        const percent = row ? rowPercent(row) : null;
        toast(row && row.status !== 'queued'
            ? `Pobieranie: ${percent == null ? 'w toku' : `${percent}%`} — otwórz ⋮, aby wstrzymać`
            : 'Utwór nie jest jeszcze pobrany', 'warning');
        return;
    
    },
    "dl-filter": async (target, _act, _key) => { ui.dlFilter = target.dataset.filter || 'all'; renderDownloads(); return; 
    },
    "play-downloads": async (_target, _act, _key) => {
        const tracks = offline.downloadsSnapshot().filter((row) => row.status === 'done' && row.track).map((row) => row.track);
        if (!tracks.length) { toast('Brak pobranych utworów', 'warning'); return; }
        setQueueContext(tracks);
        engine.playQueue(tracks);
        openPlayer();
        return;
    
    },
    "pause-downloads": async (_target, _act, _key) => { await offline.pauseDownloads('manual'); renderDownloads(); toast('Pobieranie wstrzymane'); return; 
    },
    "retry-failed": async (_target, _act, _key) => {
        const count = offline.retryAllFailed();
        toast(count ? `Ponawiam ${count} pobrań` : 'Nic do ponowienia');
        return;
    
    },
    "resume-downloads": async (_target, _act, _key) => { await offline.resumeDownloads(); renderDownloads(); toast('Wznowiono pobieranie'); return; 
    },
    "open-downloads": async (_target, _act, _key) => { go('downloads'); return; 
    },
    "clear-downloads": async (_target, _act, _key) => {
        openSheet('Wyczyścić pobrane?', [
            sheetButton('Tak, usuń wszystko', async () => {
                await offline.clearAll();
                toast('Pobrane usunięte');
                renderSettings();
            }),
            sheetButton('Anuluj', () => {}),
        ]);
        return;
    
    },
};
