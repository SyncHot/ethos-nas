// EthOS Music PWA — Queue context and playback orchestration (play a track/playlist).
// Split 1:1 out of music.js; behaviour is unchanged.

import { engine } from './player.js';
import { json, tkey } from './api.js';
import { els, errorText, toast } from './dom.js';
import { setNavActive } from './nav.js';
import { openPlayer } from './player-ui.js';
import { store, ui } from './state.js';
import { renderPlaylistDetail } from './view-library.js';

export function indexTracks(tracks) {
    (tracks || []).forEach((track) => { if (track) ui.trackIndex.set(tkey(track), track); });
}

export function trackByKey(key) {
    return ui.trackIndex.get(key) || null;
}

export function setQueueContext(tracks, currentKey = '') {
    ui.queueContext = {
        tracks: (tracks || []).filter((track) => track && !track.is_live),
        key: currentKey || '',
    };
}

export async function playStation(station) {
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

export function playTrackByKey(key) {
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

export function openPlaylistById(id, { push = true } = {}) {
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

export async function openSharedPlaylist(grantId) {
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

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "play-track": async (_target, _act, key) => { playTrackByKey(key); return; 
    },
    "open-playlist": async (target, _act, _key) => { openPlaylistById(target.dataset.id); return; 
    },
    "open-shared": async (target, _act, _key) => { openSharedPlaylist(target.dataset.id); return; 
    },
};
