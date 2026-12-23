// EthOS Music PWA — Mutations: likes, playlists, exports, NAS batch downloads, episodes, share links.
// Split 1:1 out of music.js; behaviour is unchanged.

import { getToken, apiFetch } from '../core/api.js';
import { notify } from '../core/notification-center.js';
import { startTask } from '../core/progress.js';
import { engine } from './player.js';
import { json, tkey, fmtDur, isEpisode, downloadSrc, withToken } from './api.js';
import * as offline from './offline.js';
import { errorText, openSheet, promptText, sheetButton, toast, trackDuration } from './dom.js';
import { pickPlaylist } from './menus.js';
import { renderView } from './nav.js';
import { noteNetworkError } from './net.js';
import { indexTracks, trackByKey } from './playback.js';
import { openPlayer, updatePlayer } from './player-ui.js';
import { PODCAST_AUTO_LIMIT, apiPost, isPodcastAuto, keepPlayed, likedPlaylist, persistPlaylists, podcastAutoIds, refreshLibrary, store, ui } from './state.js';
import { renderPlaylistDetail } from './view-library.js';
import { renderPodcastDetail } from './view-podcasts.js';
import { renderRadio } from './view-radio.js';

export function syncPodcastDownloads(podcastId, episodes, { limit = PODCAST_AUTO_LIMIT } = {}) {
    if (!podcastId || !isPodcastAuto(podcastId)) return 0;
    let queued = 0;
    for (const episode of (episodes || [])) {
        if (!episode) continue;
        if (offline.rowFor(episode) || offline.hasLocal(episode)) continue;
        offline.downloadEpisode(episode);
        queued += 1;
        if (queued >= limit) break;
    }
    if (queued) toast(`${queued} new episodes in the download queue`);
    return queued;
}

export function syncAllPodcastDownloads() {
    const ids = podcastAutoIds();
    if (!ids.size) return;
    (store.podcasts.subscribed || []).forEach((podcast) => {
        if (!ids.has(String(podcast.id))) return;
        const episodes = store.podcasts.episodes?.[podcast.id] || [];
        syncPodcastDownloads(podcast.id, episodes);
    });
}

export async function toggleFavourite(stationId) {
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
        toast(`Favorites not synced: ${errorText(error)}`, 'warning');
    }
    if (ui.view === 'radio') renderRadio();
}

export function sharedYoutubeId(text) {
    const match = /(?:youtu\.be\/|v=|shorts\/|embed\/)([A-Za-z0-9_-]{11})/.exec(String(text || ''));
    return match ? match[1] : '';
}

export function sharedTrack({ url, text, title }) {
    const raw = String(url || '').trim();
    const haystack = raw || String(text || '');
    const yt = sharedYoutubeId(haystack);
    if (yt) {
        return { id: yt, title: String(title || '').trim() || 'Shared track', artist: '', thumbnail: '', file_url: '' };
    }
    if (/^https?:\/\//i.test(raw)) {
        return { id: '', title: String(title || '').trim() || 'Shared file', artist: '', thumbnail: '', file_url: raw };
    }
    return null;
}

export function handleSharedLink(payload) {
    const track = sharedTrack(payload);
    if (!track) { toast('Could not recognise this link', 'warning'); return; }
    indexTracks([track]);
    const nodes = [
        sheetButton('Play now', () => { engine.playQueue([track]); openPlayer(); }),
        sheetButton('Download to this device', () => {
            if (isEpisode(track)) offline.downloadEpisode(track);
            else offline.downloadTrack(track);
            toast('Download added to the queue');
        }),
        sheetButton('Add to playlist', () => pickPlaylist(track)),
    ];
    if (track.id) nodes.push(sheetButton('Download to NAS (m4a)', () => downloadToNas(track)));
    openSheet(track.title, nodes);
}

export function serverKey(track) {
    return `${track?.id || ''}|${track?.title || ''}`;
}

export async function reorderPlaylist(from, to) {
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
        toast(`Could not save the order: ${errorText(error)}`, 'error');
        await refreshLibrary({ force: true }).catch(() => {});
    }
}

export async function removeFromPlaylist(track) {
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
        toast(`Could not remove the track: ${errorText(error)}`, 'error');
    }
}

export async function exportTrack(track) {
    const src = downloadSrc(track);
    if (!src) { toast('There is nothing to export this track from', 'warning'); return; }
    toast('Preparing the file…');
    try {
        const res = await apiFetch(src);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        const name = exportName(track, res.headers.get('content-type') || blob.type);
        triggerDownload(URL.createObjectURL(blob), name);
        toast(`Saved “${name}” w plikach telefonu`);
    } catch (error) {
        noteNetworkError();
        toast(`Export failed: ${errorText(error)}`, 'error');
    }
}

export function exportPlaylistZip(playlist) {
    if (!playlist?.id) return;
    const url = withToken(`/api/music/export/zip?playlist_id=${encodeURIComponent(playlist.id)}`);
    triggerDownload(url, '');
    toast('The playlist archive is downloading to your phone');
}

export function exportExtension(type) {
    const map = {
        'audio/mp4': 'm4a', 'audio/mpeg': 'mp3', 'audio/webm': 'webm',
        'audio/ogg': 'ogg', 'audio/aac': 'aac', 'audio/opus': 'opus',
    };
    return map[String(type || '').split(';')[0].trim().toLowerCase()] || 'm4a';
}

export function exportName(track, type) {
    const base = `${track?.artist ? `${track.artist} - ` : ''}${track?.title || 'track'}`;
    const clean = base.replace(/[\\/:*?"<>|]+/g, ' ').replace(/\s{2,}/g, ' ').trim().slice(0, 120);
    return `${clean || 'track'}.${exportExtension(type)}`;
}

export function triggerDownload(url, name) {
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

export async function prunePlayedEpisodes(track) {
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
    if (removed) toast(`Removed ${removed} older episodes (keeping ${keep})`);
    return removed;
}

export async function downloadToNas(track) {
    try {
        await apiPost('/api/music/download', { video_id: track.id, url: track.file_url || '' });
        toast('NAS download started');
    } catch (error) {
        toast(`NAS download failed: ${errorText(error)}`, 'error');
    }
}

export async function downloadPlaylistToNas() {
    const playlist = ui.activePlaylist;
    if (!playlist) return;
    if (ui.net !== 'online') { toast('Downloading to the NAS needs a connection', 'warning'); return; }
    const ids = (playlist.tracks || [])
        .map((track) => String(track?.id || ''))
        .filter((id) => /^[A-Za-z0-9_-]{6,}$/.test(id))
        .slice(0, 100);
    if (!ids.length) {
        toast('This playlist has no YouTube tracks that can be downloaded to the NAS', 'warning');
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
        title: `NAS: ${playlist.name || 'playlist'}`,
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
            title: 'Downloading to the NAS',
            // The backend detail already carries the install instruction when
            // the engine is missing — never append a second one (#379).
            message: errorText(error),
        });
        return;
    }
    pollNasBatch(task);
}

export function pollNasBatch(task) {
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
                detail: `${settled}/${total} · ${failed ? `${failed} errors` : 'no errors'}`,
            });
            if (!progress.running && total > 0) {
                stopped = true;
                if (failed) task.finish('failed', { detail: `${done} done, ${failed} failed` });
                else task.finish('done', { wait: true, detail: `${done} files in the NAS library` });
                setTimeout(() => document.getElementById('mu-nas-task')?.remove(), 4000);
                toast(failed
                    ? `NAS: ${done} downloaded, ${failed} errors`
                    : `NAS: ${done} tracks in the library`, failed ? 'warning' : 'info');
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

export async function saveQueueAsPlaylist() {
    const tracks = (engine.queue || []).filter(Boolean);
    if (!tracks.length) { toast('The queue is empty', 'warning'); return; }
    const name = await promptText('Save queue as playlist', 'Playlist name');
    if (!name) return;
    try {
        const created = await apiPost('/api/music/playlists', { name });
        const id = created?.id;
        if (!id) throw new Error('The server did not return a playlist id');
        for (const track of tracks.slice(0, 100)) {
            await json(`/api/music/playlists/${encodeURIComponent(id)}/tracks`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ track }),
            });
        }
        await refreshLibrary({ force: true });
        toast(`Saved “${name}” — ${tracks.length} tracks`);
    } catch (error) {
        noteNetworkError();
        toast(`Could not save the queue: ${errorText(error)}`, 'error');
    }
}

export async function openChapters(track) {
    const url = track?.chapters_url;
    if (!url) return;
    try {
        const data = await json(`/api/music/chapters?url=${encodeURIComponent(url)}`);
        const list = (data.chapters || []).slice(0, 100);
        if (!list.length) { toast('This episode has no chapters', 'warning'); return; }
        const nodes = list.map((chapter) => sheetButton(`${fmtDur(chapter.start)} · ${chapter.title}`, () => {
            engine.playQueue([track]);
            openPlayer();
            setTimeout(() => engine.seek(chapter.start), 500);
        }));
        openSheet('Chapters', nodes);
    } catch (error) {
        toast(`Could not load chapters: ${errorText(error)}`, 'error');
    }
}

export async function markEpisodePlayed(key) {
    const track = trackByKey(key) || offline.rowFor(key)?.track;
    if (!track) return;
    const duration = trackDuration(track);
    if (!duration) { toast('Episode length unknown', 'warning'); return; }
    await offline.savePosition(track, duration);
    toast('Marked as played');
    if (ui.view === 'podcast') renderPodcastDetail();
}

export async function decorateEpisodeRows(root) {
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
        badge.textContent = 'played';
        row.append(badge);
    }));
}

export async function toggleLike(track) {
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
        toast(`Likes not synced: ${errorText(error)}`, 'warning');
    }
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "batch-to-nas": async (_target, _act, _key) => { downloadPlaylistToNas(); return; 
    },
};
