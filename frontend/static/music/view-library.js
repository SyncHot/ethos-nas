// EthOS Music PWA — Library view: playlists, NAS server tab, playlist detail.
// Split 1:1 out of music.js; behaviour is unchanged.

import { logError } from '../core/logger.js';
import { engine } from './player.js';
import { json, tkey, fmtBytes, artUrl } from './api.js';
import * as offline from './offline.js';
import { exportPlaylistZip } from './actions.js';
import { cardHtml, closeSheet, els, emptyHtml, errorHtml, errorText, esc, htmlList, hydrateCovers, openSheet, promptText, rowHtml, sheetButton, toast } from './dom.js';
import { go } from './nav.js';
import { noteNetworkError } from './net.js';
import { indexTracks, setQueueContext } from './playback.js';
import { mostPlayed, openPlayer } from './player-ui.js';
import { LIKED_PLAYLIST_ID, apiPost, persistPlaylists, refreshLibrary, store, ui } from './state.js';
import { DL_ACTIVE } from './view-downloads.js';

export function playlistOfflineStats(playlist, statusIndex = null) {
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

export function playlistBadgeHtml(stats) {
    if (!stats.total) return '';
    const icon = stats.state === 'full' ? '✓' : '↓';
    return `<span class="mu-card-badge ${stats.state}">${icon} ${stats.done}/${stats.total}</span>`;
}

export function playlistBadgeTitle(stats) {
    if (stats.state === 'full') return `Cała playlista (${stats.total}) jest na tym urządzeniu`;
    if (stats.state === 'partial') return `${stats.done} z ${stats.total} na urządzeniu`
        + (stats.pending ? `, ${stats.pending} w kolejce` : '');
    return `Nic z ${stats.total} utworów nie jest jeszcze pobrane`;
}

export function updatePlaylistBadges() {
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

export function libraryTabsHtml() {
    const tab = (id, label) => `<button type="button" class="mu-tab${ui.libTab === id ? ' active' : ''}"
        data-act="lib-tab" data-tab="${id}" role="tab" aria-selected="${ui.libTab === id}">${label}</button>`;
    return `<div class="mu-tabs" role="tablist" aria-label="Biblioteka">${tab('playlists', 'Playlisty')}${tab('server', 'Na serwerze')}</div>`;
}

export function playlistsHtml() {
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

export function renderLibrary() {
    els.content.innerHTML = `
        <h1 class="mu-h1">Biblioteka</h1>
        ${libraryTabsHtml()}
        <div data-lib-body></div>`;
    paintLibrary();
}

export function paintLibrary() {
    const body = document.querySelector('[data-lib-body]');
    if (!body) return;
    if (ui.libTab === 'server') { renderServerTab(); return; }
    body.innerHTML = playlistsHtml();
    hydrateCovers(body);
}

export function serverTracks() {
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

export function paintServerList() {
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

export function renderServerTab() {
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

export async function loadServerLibrary({ reset = false } = {}) {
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

export async function renderPlaylistDetail() {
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

export function paintPlaylistTracks() {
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

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "lib-tab": async (target, _act, _key) => { ui.libTab = target.dataset.tab === 'server' ? 'server' : 'playlists'; paintLibrary(); return; 
    },
    "refresh-library": async (_target, _act, _key) => {
        await refreshLibrary({ force: true });
        toast(ui.net === 'online' ? 'Biblioteka odświeżona' : 'Bez połączenia — zostaje ostatnia kopia');
        return;
    
    },
    "server-reload": async (_target, _act, _key) => { await loadServerLibrary({ reset: true }); return; 
    },
    "server-shrink": async (_target, _act, _key) => {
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
    
    },
    "server-more": async (_target, _act, _key) => { await loadServerLibrary(); return; 
    },
    "server-play-artist": async (target, _act, _key) => {
        const artist = target.dataset.artist || '';
        const tracks = serverTracks().filter((track) => (track.artist || 'Bez wykonawcy') === artist);
        if (!tracks.length) return;
        setQueueContext(tracks);
        engine.playQueue(tracks, 0);
        openPlayer();
        return;
    
    },
    "rename-playlist": async (_target, _act, _key) => {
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
    
    },
    "import-m3u": async (_target, _act, _key) => {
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
    
    },
    "export-playlist": async (_target, _act, _key) => { exportPlaylistZip(ui.activePlaylist); return; 
    },
    "play-playlist": async (_target, _act, _key) => { if (ui.activePlaylist?.tracks?.length) { engine.playQueue(ui.activePlaylist.tracks); openPlayer(); } return; 
    },
    "shuffle-playlist": async (_target, _act, _key) => {
        const tracks = ui.activePlaylist?.tracks || [];
        if (tracks.length) {
            const shuffled = tracks.slice().sort(() => Math.random() - 0.5);
            engine.playQueue(shuffled);
            openPlayer();
        }
        return;
    
    },
    "download-playlist": async (_target, _act, _key) => {
        const tracks = ui.activePlaylist?.tracks || [];
        const queued = offline.downloadPlaylist(tracks);
        toast(queued ? `${queued} utworów w kolejce pobierania` : 'Wszystko z tej playlisty jest już na urządzeniu');
        return;
    
    },
    "delete-playlist": async (_target, _act, _key) => {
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
    
    },
};
