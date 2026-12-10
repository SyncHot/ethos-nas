// EthOS Music PWA — Podcasts view: catalogue, detail, episodes, feeds.
// Split 1:1 out of music.js; behaviour is unchanged.

import { logError } from '../core/logger.js';
import { engine } from './player.js';
import { json, isEpisode, sha16 } from './api.js';
import * as offline from './offline.js';
import { decorateEpisodeRows, markEpisodePlayed, prunePlayedEpisodes, syncPodcastDownloads } from './actions.js';
import { $, cardHtml, els, emptyHtml, errorHtml, errorText, esc, hydrateCovers, loadingHtml, promptText, rowHtml, toast } from './dom.js';
import { go, setNavActive } from './nav.js';
import { noteNetworkError } from './net.js';
import { indexTracks, setQueueContext } from './playback.js';
import { RATE_STEPS, paintRateChip } from './player-ui.js';
import { apiPost, applyState, introSkip, isPodcastAuto, keepPlayed, podcastRate, ratePrefs, setIntroSkip, setKeepPlayed, setPodcastAuto, setPodcastRate, store, ui } from './state.js';

export async function ensurePodcastCatalog() {
    if (ui.podcastCatalog) return ui.podcastCatalog;
    const data = await json('/api/music/podcasts/catalog?limit=80&sort=popular');
    ui.podcastCatalog = data;
    return data;
}

export async function renderPodcasts() {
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

export function renderPodcastsOffline() {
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

export function podcastFromCatalog(id) {
    const items = ui.podcastCatalog?.items || [];
    return items.find((item) => item.id === id) || null;
}

export async function openPodcast(id, { push = true } = {}) {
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

export async function renderPodcastDetail() {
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

export async function refreshPodcast(pod, subscribed) {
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

export async function addCustomFeed() {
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

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "episode-played": async (_target, _act, key) => { await markEpisodePlayed(key); return; 
    },
    "open-podcast": async (target, _act, _key) => { openPodcast(target.dataset.id); return; 
    },
    "add-feed": async (_target, _act, _key) => { addCustomFeed(); return; 
    },
    "podcast-refresh": async (_target, _act, _key) => {
        const pod = ui.activePodcast;
        if (!pod) return;
        if (ui.net !== 'online') { toast('Odświeżenie odcinków wymaga połączenia', 'warning'); return; }
        ui.podcastFailedId = null;
        refreshPodcast(pod, (store.podcasts.subscribed || []).find((item) => item.id === pod.id));
        return;
    
    },
    "podcast-auto": async (target, _act, _key) => {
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
    
    },
    "podcast-rate": async (target, _act, _key) => {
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
    
    },
    "podcast-intro": async (target, _act, _key) => {
        const id = target.dataset.id || '';
        if (!id) return;
        const value = await promptText('Pomiń intro', 'Sekundy (0 = nie pomijaj, maks. 300)');
        const seconds = setIntroSkip(id, value);
        toast(seconds ? `Intro pomijane: ${seconds} s` : 'Pomijanie intra wyłączone');
        if (ui.view === 'podcast') renderPodcastDetail();
        return;
    
    },
    "podcast-keep": async (target, _act, _key) => {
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
    
    },
    "podcast-unsubscribe": async (target, _act, _key) => {
        try {
            await json(`/api/music/podcasts/${target.dataset.id}`, { method: 'DELETE' });
            store.podcasts.subscribed = (store.podcasts.subscribed || []).filter((item) => item.id !== target.dataset.id);
            toast('Subskrypcja usunięta');
            go('podcasts');
        } catch (error) { toast(errorText(error), 'error'); }
        return;
    
    },
};
