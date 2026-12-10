// EthOS Music PWA — Search view: results, suggestions, filters, history.
// Split 1:1 out of music.js; behaviour is unchanged.

import { logError, logWarn } from '../core/logger.js';
import { json, tkey, fmtBytes } from './api.js';
import * as offline from './offline.js';
import { $, cardHtml, els, emptyHtml, errorHtml, errorText, esc, hydrateCovers, loadingHtml, rowHtml, toast } from './dom.js';
import { noteNetworkError } from './net.js';
import { indexTracks, setQueueContext } from './playback.js';
import { pushSearchHistory, searchHistory, ui } from './state.js';
import { CATEGORIES } from './view-home.js';
import { stationRowHtml } from './view-radio.js';

export function emptySearchState(query) {
    return {
        query: query || '',
        tracks: [],
        tracksTotal: 0,
        hasMore: false,
        nextOffset: 0,
        podcasts: [],
        radio: [],
        library: [],
        playlists: [],
    };
}

export function paintSearchIntro() {
    const results = $('mu-results');
    if (!results) return;
    const history = searchHistory();
    const local = offline.stats();
    const localLine = local.count
        ? `<p class="mu-muted">Na tym urządzeniu: ${local.count} utworów · ${fmtBytes(local.bytes)} — wpisz frazę, żeby szukać także bez sieci.</p>`
        : '';
    results.innerHTML = `${localLine}${history.length
        ? `<h2 class="mu-section-title">Ostatnie wyszukiwania</h2>${history.map((q) => `
            <div class="mu-row" data-act="history" data-query="${esc(q)}" role="button" tabindex="0">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main"><div class="mu-row-title">${esc(q)}</div></div>
            </div>`).join('')}`
        : emptyHtml('Wpisz tytuł, wykonawcę, podcast albo stację radiową.')}`;
}

export const SEARCH_FILTERS = [
    { id: 'all', label: 'Wszystko' },
    { id: 'tracks', label: 'Utwory' },
    { id: 'podcasts', label: 'Podcasty' },
    { id: 'radio', label: 'Radio' },
    { id: 'library', label: 'Biblioteka NAS' },
    { id: 'playlists', label: 'Playlisty' },
];

export function searchFilterChips() {
    return `<div class="mu-chips" role="tablist" aria-label="Filtr wyników">${SEARCH_FILTERS.map((filter) => `
        <button type="button" class="mu-chip${ui.searchFilter === filter.id ? ' active' : ''}"
                data-act="search-filter" data-filter="${filter.id}"
                role="tab" aria-selected="${ui.searchFilter === filter.id}">${filter.label}</button>`).join('')}</div>`;
}

export function paintSearchResults() {
    const state = ui.searchState;
    const results = $('mu-results');
    if (!state || !results) return;
    const suggest = $('mu-suggest');
    if (suggest) suggest.hidden = true;
    const filter = ui.searchFilter;
    const show = (kind) => filter === 'all' || filter === kind;
    // The device is always searched: it works offline and adds the copies the
    // NAS search does not know about (e.g. a playlist downloaded on the train).
    const local = offline.searchLocal(state.query, { limit: 20 })
        .filter((track) => !state.tracks.some((item) => tkey(item) === tkey(track)));
    indexTracks(local);
    const empty = !local.length && !state.tracks.length && !state.podcasts.length && !state.radio.length
        && !state.library.length && !state.playlists.length;
    const stats = offline.stats();
    const offlineHint = ui.net === 'online' || !stats.count ? ''
        : `<p class="mu-muted">Szukasz też w ${stats.count} utworach na telefonie.</p>`;
    results.innerHTML = `
        ${searchFilterChips()}
        ${offlineHint}
        ${local.length && show('tracks')
            ? `<h2 class="mu-section-title">Na tym urządzeniu</h2>${local.map((track) => rowHtml(track, { ctx: 'local' })).join('')}` : ''}
        ${state.tracks.length && show('tracks') ? `<h2 class="mu-section-title">Utwory</h2>${state.tracks.map((track) => rowHtml(track, { ctx: 'search' })).join('')}` : ''}
        ${state.hasMore && show('tracks') ? `<button type="button" class="mu-more" data-act="more-tracks" data-offset="${state.nextOffset}">Więcej wyników</button>` : ''}
        ${state.podcasts.length && show('podcasts') ? `<h2 class="mu-section-title">Podcasty</h2><div class="mu-grid">${state.podcasts.slice(0, 6).map((podcast) => cardHtml({
        image: podcast.cover_url || podcast.image,
        label: podcast.name,
        sub: podcast.author || '',
        act: 'open-podcast',
        id: podcast.id,
    })).join('')}</div>` : ''}
        ${state.radio.length && show('radio') ? `<h2 class="mu-section-title">Stacje radiowe</h2>${state.radio.slice(0, 8).map((station) => stationRowHtml(station)).join('')}` : ''}
        ${state.library.length && show('library') ? `<h2 class="mu-section-title">Biblioteka NAS</h2>${state.library.map((track) => rowHtml(track, { ctx: 'library' })).join('')}` : ''}
        ${state.playlists.length && show('playlists') ? `<h2 class="mu-section-title">Playlisty</h2>${state.playlists.map((playlist) => `
            <div class="mu-row" data-act="open-playlist" data-id="${esc(playlist.id || '')}" role="button" tabindex="0">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(playlist.name || '')}</div>
                    <div class="mu-row-sub">${esc(String(playlist.tracks_count || 0))} utworów</div>
                </div>
            </div>`).join('')}` : ''}
        ${empty ? emptyHtml(ui.net === 'online'
            ? 'Brak wyników.'
            : `Brak wyników. Bez sieci szukam tylko w ${stats.count} pobranych utworach.`) : ''}
    `;
    setQueueContext(local.length && ui.net !== 'online' ? local : state.tracks);
    hydrateCovers(results);
}

export function renderSearch() {
    const state = ui.searchState;
    els.content.innerHTML = `
        <input class="mu-searchfield" id="mu-search-input" type="search" placeholder="Czego chcesz posłuchać?"
               autocomplete="off" aria-label="Szukaj muzyki" value="${esc(state?.query || '')}">
        <div class="mu-chips" id="mu-search-chips">
            ${CATEGORIES.map((category, index) => `<button type="button" class="mu-chip" data-act="category" data-index="${index}">${esc(category.name)}</button>`).join('')}
        </div>
        <div class="mu-suggest" id="mu-suggest" hidden></div>
        <div id="mu-results"></div>
    `;
    if (state) paintSearchResults();
    else paintSearchIntro();
    const input = $('mu-search-input');
    if (!input) return;
    let suggestTimer = null;
    let searchTimer = null;
    input.addEventListener('input', () => {
        const value = input.value.trim();
        clearTimeout(suggestTimer);
        clearTimeout(searchTimer);
        if (value.length < 2) {
            const suggest = $('mu-suggest');
            if (suggest) suggest.hidden = true;
            return;
        }
        suggestTimer = setTimeout(() => loadSuggestions(value), 140);
        // Android searches while you type; Enter still submits immediately.
        searchTimer = setTimeout(() => runSearch(value, { record: false }), 350);
    });
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            clearTimeout(searchTimer);
            const value = input.value.trim();
            if (value) runSearch(value);
        }
    });
    input.focus({ preventScroll: true });
}

export async function loadSuggestions(query) {
    const seq = ++ui.suggestSeq;
    try {
        const data = await json(`/api/music/search/suggest?q=${encodeURIComponent(query)}&limit=8`);
        if (seq !== ui.suggestSeq) return;
        const items = data.items || [];
        const box = $('mu-suggest');
        if (!box) return;
        if (!items.length) { box.hidden = true; return; }
        box.innerHTML = items.map((item) => `
            <div class="mu-suggest-item" data-act="suggest" data-type="${esc(item.type)}"
                 data-id="${esc(item.id || '')}" data-title="${esc(item.title || '')}"
                 data-sub="${esc(item.subtitle || '')}" data-image="${esc(item.image || '')}">
                <span class="mu-suggest-kind">${esc(item.type)}</span>
                ${item.image ? `<img class="mu-suggest-thumb" src="${esc(item.image)}" alt="" loading="lazy">` : ''}
                <span class="mu-suggest-main">
                    <span class="mu-suggest-title">${esc(item.title || '')}</span>
                    <span class="mu-suggest-sub">${esc(item.subtitle || '')}</span>
                </span>
            </div>`).join('');
        box.hidden = false;
    } catch (error) {
        logWarn('Music suggestions failed', errorText(error));
    }
}

export async function runSearch(query, { append = false, record = true } = {}) {
    const q = String(query || '').trim();
    if (!q) return;
    const seq = ++ui.searchSeq;
    if (!append) {
        ui.searchState = emptySearchState(q);
        ui.searchStations = [];
        if (record) pushSearchHistory(q);
        const box = $('mu-results');
        if (box) box.innerHTML = loadingHtml();
    }
    const state = ui.searchState;
    if (!state) return;
    const offset = append ? state.nextOffset : 0;
    try {
        const data = await json(`/api/music/search?type=all&q=${encodeURIComponent(q)}&limit=20&offset=${offset}`);
        if (seq !== ui.searchSeq || ui.searchState !== state) return;
        const page = data.tracks?.items || [];
        const seen = new Set(state.tracks.map((track) => tkey(track)));
        page.forEach((track) => {
            if (!track || seen.has(tkey(track))) return;
            seen.add(tkey(track));
            state.tracks.push(track);
        });
        state.tracksTotal = Number(data.tracks?.total) || state.tracks.length;
        state.hasMore = !!data.tracks?.has_more;
        state.nextOffset = offset + page.length;
        if (!append) {
            state.podcasts = data.podcasts?.items || [];
            state.radio = data.radio?.items || [];
            state.library = data.library?.items || [];
            state.playlists = data.playlists?.items || [];
            ui.searchStations = state.radio;
        }
        indexTracks(state.tracks);
        indexTracks(state.library);
        paintSearchResults();
    } catch (error) {
        if (seq !== ui.searchSeq) return;
        if (append) {
            toast(`Nie udało się wczytać kolejnych wyników: ${errorText(error)}`, 'warning');
            return;
        }
        noteNetworkError();
        const box = $('mu-results');
        const stats = offline.stats();
        if (box) {
            box.innerHTML = stats.count
                ? `${errorHtml(`Wyszukiwanie w NAS nie powiodło się: ${errorText(error)}`)}
                   <h2 class="mu-section-title">Na tym urządzeniu</h2>
                   ${offline.searchLocal(q, { limit: 20 }).map((track) => rowHtml(track, { ctx: 'local' })).join('')
                     || emptyHtml('Brak pobranych utworów pasujących do tej frazy.')}`
                : errorHtml(`Wyszukiwanie nie powiodło się: ${errorText(error)}`);
            hydrateCovers(box);
        }
        logError('Music search failed', `${q}: ${errorText(error)}`);
    }
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "search-filter": async (target, _act, _key) => { ui.searchFilter = target.dataset.filter || 'all'; paintSearchResults(); return; 
    },
    "history": async (target, _act, _key) => { runSearch(target.dataset.query); return; 
    },
    "more-tracks": async (_target, _act, _key) => { if (ui.searchState) runSearch(ui.searchState.query, { append: true }); return; 
    },
};
