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
    button.textContent = pending ? `Downloads · ${pending} in progress` : 'Downloads';
}

export function openRowMenu(track, ctx) {
    if (!track) return;
    const nodes = [
        sheetButton('Play now', () => engine.playQueue([track])),
        sheetButton('Play next', () => engine.playNext(track)),
        sheetButton('Add to queue', () => engine.addToQueue(track)),
        sheetButton('Add to playlist', () => pickPlaylist(track)),
    ];
    if (!isEpisode(track) && !track.is_live && track.id && ctx !== 'server') {
        nodes.push(sheetButton('Download to NAS (m4a)', () => downloadToNas(track)));
    }
    if (!track.is_live && downloadSrc(track)) {
        nodes.push(sheetButton('Export to phone', () => exportTrack(track)));
    }
    if (isEpisode(track) && ctx !== 'live') {
        nodes.push(sheetButton('Mark as played', () => markEpisodePlayed(tkey(track))));
        if (track.chapters_url) nodes.push(sheetButton('Chapters', () => openChapters(track)));
    }
    if (!track.is_live) {
        nodes.push(sheetButton(offline.hasLocal(track) ? 'Remove from this device' : 'Download to this device', async () => {
            if (offline.hasLocal(track)) {
                await offline.deleteDownload(track);
                toast('Removed from the device');
            } else if (isEpisode(track)) {
                offline.downloadEpisode(track);
                toast('Downloading episode…');
            } else {
                offline.downloadTrack(track);
                toast('Downloading the track…');
            }
            if (ui.view === 'downloads') renderDownloads();
        }));
    }
    if (ctx === 'playlist' && ui.activePlaylist && !ui.activePlaylist.read_only) {
        const playlistTracks = ui.activePlaylist.tracks || [];
        const index = playlistTracks.findIndex((item) => tkey(item) === tkey(track));
        if (index > 0) {
            nodes.push(sheetButton('Move up', () => reorderPlaylist(index, index - 1)));
        }
        if (index >= 0 && index < playlistTracks.length - 1) {
            nodes.push(sheetButton('Move down', () => reorderPlaylist(index, index + 1)));
        }
        nodes.push(sheetButton('Remove from playlist', () => removeFromPlaylist(track)));
    }
    if (ctx === 'liked') {
        nodes.push(sheetButton('Remove from liked', () => toggleLike(track)));
    }
    openSheet(track.title || 'Track', nodes);
}

export function openDownloadMenu(key) {
    const row = offline.rowFor(key);
    if (!row) return;
    const nodes = [];
    if (row.status === 'done') {
        nodes.push(sheetButton('Play', () => engine.playQueue([row.track])));
    }
    if (row.status === 'downloading') {
        nodes.push(sheetButton('Cancel download', async () => {
            await offline.cancelDownload(key);
            toast('Download cancelled — the track stays on the list');
        }));
    }
    if (row.status === 'queued' || row.status === 'downloading') {
        nodes.push(sheetButton('Pause all downloads', async () => {
            await offline.pauseDownloads('manual');
            toast('Downloads paused');
        }));
    }
    if (['paused', 'cancelled', 'failed', 'waiting'].includes(row.status)) {
        nodes.push(sheetButton('Resume download', () => { offline.retryDownload(key); toast('Download resumed'); }));
    }
    if (row.track && !row.track.is_live && downloadSrc(row.track)) {
        nodes.push(sheetButton('Export to phone', () => exportTrack(row.track)));
    }
    nodes.push(sheetButton(row.status === 'done' ? 'Remove from device' : 'Remove from device (cannot be resumed)', async () => {
        await offline.deleteDownload(key);
        toast('Removed from the device');
    }));
    openSheet(row.track?.title || 'Downloads', nodes);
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
            toast(`Added to "${playlist.name}"`);
        } catch (error) {
            toast(`Could not add: ${errorText(error)}`, 'error');
        }
    }));
    nodes.push(sheetButton('+ New playlist', async () => {
        const name = await promptText('New playlist', 'Playlist name');
        if (name) await createPlaylist(name, track);
    }));
    openSheet('Add to playlist', nodes);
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
        toast(`Created "${name}"`);
        if (ui.view === 'library') renderLibrary();
    } catch (error) {
        toast(`Could not create the playlist: ${errorText(error)}`, 'error');
    }
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "track-menu": async (target, _act, key) => { openRowMenu(trackByKey(key), target.dataset.ctx || 'search'); return;
    },
    "new-playlist": async (_target, _act, _key) => { const name = await promptText('New playlist', 'Playlist name'); if (name) await createPlaylist(name); return;
    },
};
