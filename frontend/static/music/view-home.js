// EthOS Music PWA — Home view: greeting, categories, recently played.
// Split 1:1 out of music.js; behaviour is unchanged.

import { tkey, artUrl } from './api.js';
import { $, cardHtml, els, emptyHtml, esc, nowGreeting, rowHtml } from './dom.js';
import { indexTracks, setQueueContext } from './playback.js';
import { store } from './state.js';
import { runSearch } from './view-search.js';

export const CATEGORIES = [
    { name: 'Polskie hity', query: 'polskie hity 2025', color: '#e13300' },
    { name: 'Polski rap', query: 'polski rap', color: '#d80073' },
    { name: 'Disco polo', query: 'disco polo klasyki', color: '#8d67ab' },
    { name: 'Rock', query: 'polski rock klasyka', color: '#da2b60' },
    { name: 'Elektronika', query: 'polska muzyka elektroniczna', color: '#148a08' },
    { name: 'Jazz', query: 'polski jazz', color: '#f5a800' },
    { name: 'Klasyka', query: 'muzyka klasyczna chopin', color: '#537eec' },
    { name: 'Podcasty', query: 'kryminał', color: '#b0c4de' },
];

export function renderHome() {
    const recent = store.history.slice(0, 8);
    indexTracks(recent);
    setQueueContext(recent);
    const playlistCards = store.playlists.slice(0, 6).map((playlist) => cardHtml({
        image: artUrl(playlist.tracks?.[0] || {}),
        label: playlist.name,
        sub: `${playlist.tracks?.length || 0} utworów`,
        act: 'open-playlist',
        id: playlist.id,
        playlistId: playlist.id,
        coverKey: playlist.tracks?.[0] ? tkey(playlist.tracks[0]) : '',
    })).join('');

    els.content.innerHTML = `
        <h1 class="mu-h1">${esc(nowGreeting())}</h1>
        <div class="mu-grid">
            <div class="mu-tile tile-radio" data-act="go" data-view="radio" role="button" tabindex="0">Radio</div>
            <div class="mu-tile tile-podcasts" data-act="go" data-view="podcasts" role="button" tabindex="0">Podcasty</div>
            <div class="mu-tile tile-downloads" data-act="go" data-view="downloads" role="button" tabindex="0">Pobrane</div>
            <div class="mu-tile tile-library" data-act="go" data-view="library" role="button" tabindex="0">Biblioteka</div>
        </div>
        ${recent.length ? `<h2 class="mu-section-title">Ostatnio odtwarzane</h2>${recent.map((track) => rowHtml(track, { ctx: 'home' })).join('')}` : ''}
        ${playlistCards ? `<h2 class="mu-section-title">Twoje playlisty</h2><div class="mu-grid">${playlistCards}</div>` : ''}
        ${!recent.length && !playlistCards ? emptyHtml('Zacznij od wyszukania utworu — wszystko, co dodasz do playlisty, pobierze się na telefon.') : ''}
    `;
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "category": async (target, _act, _key) => {
        const category = CATEGORIES[Number(target.dataset.index)];
        if (category) { const input = $('mu-search-input'); if (input) input.value = category.query; runSearch(category.query); }
        return;
    
    },
};
