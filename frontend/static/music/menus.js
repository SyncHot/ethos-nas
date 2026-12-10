// EthOS Music PWA — Row/download menus and playlist pickers.
// Split 1:1 out of music.js; behaviour is unchanged.

import { engine } from './player.js';
import { json, tkey, isEpisode, downloadSrc } from './api.js';
import * as offline from './offline.js';
import { downloadToNas, exportTrack, markEpisodePlayed, openChapters, removeFromPlaylist, reorderPlaylist, toggleLike } from './actions.js';
import { els, errorText, openSheet, promptText, sheetButton, toast } from './dom.js';
import { trackByKey } from './playback.js';
import { LIKED_PLAYLIST_ID, apiPost, persistPlaylists, store, ui } from './state.js';
import { renderDownloads } from './view-downloads.js';
import { renderLibrary } from './view-library.js';

export function updateDownloadsMenu() {
    const button = els.menu?.querySelector('[data-action="downloads"]');
    if (!button) return;
    const pending = offline.downloadsSnapshot()
        .filter((row) => ['queued', 'downloading', 'waiting'].includes(row.status)).length;
    button.textContent = pending ? `Pobrane · ${pending} w toku` : 'Pobrane';
}

export function openRowMenu(track, ctx) {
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

export function openDownloadMenu(key) {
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

export async function pickPlaylist(track) {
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

export async function createPlaylist(name, firstTrack = null) {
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

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "track-menu": async (target, _act, key) => { openRowMenu(trackByKey(key), target.dataset.ctx || 'search'); return; 
    },
    "new-playlist": async (_target, _act, _key) => { const name = await promptText('Nowa playlista', 'Nazwa playlisty'); if (name) await createPlaylist(name); return; 
    },
};
