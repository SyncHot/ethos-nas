// EthOS Music PWA — Radio view: stations, categories, favourites.
// Split 1:1 out of music.js; behaviour is unchanged.

import { logError } from '../core/logger.js';
import { json } from './api.js';
import { toggleFavourite } from './actions.js';
import { $, els, emptyHtml, errorHtml, errorText, esc, loadingHtml } from './dom.js';
import { noteNetworkError } from './net.js';
import { playStation } from './playback.js';
import { store, ui } from './state.js';

export async function ensureStations() {
    if (ui.stations) return ui.stations;
    const data = await json('/api/music/radio/stations');
    ui.stations = data.stations || [];
    ui.stationCategories = data.categories || [];
    return ui.stations;
}

export function stationRowHtml(station, { favourite = store.radioFavorites.includes(station.id) } = {}) {
    return `
    <div class="mu-row idle-hidden" data-act="play-station" data-station="${esc(station.id)}" role="button" tabindex="0">
        ${station.logo ? `<img class="mu-row-art logo" src="${esc(station.logo)}" alt="" loading="lazy">`
        : '<span class="mu-row-art" aria-hidden="true"></span>'}
        <div class="mu-row-main">
            <div class="mu-row-title">${esc(station.name)}</div>
            <div class="mu-row-sub">${esc([station.city, station.category].filter(Boolean).join(' · '))}</div>
        </div>
        <button type="button" class="mu-row-more" data-act="station-fav" data-station="${esc(station.id)}"
                aria-label="Ulubione">${favourite ? '★' : '☆'}</button>
    </div>`;
}

export async function renderRadio() {
    if (ui.net !== 'online') { renderRadioOffline(); return; }
    els.content.innerHTML = `
        <h1 class="mu-h1">Radio</h1>
        <input class="mu-searchfield" id="mu-radio-filter" type="search" placeholder="Szukaj stacji…" aria-label="Szukaj stacji">
        <div class="mu-chips" id="mu-radio-chips"></div>
        <div id="mu-radio-recent"></div>
        <div id="mu-radio-fav"></div>
        <div id="mu-radio-list">${loadingHtml()}</div>
    `;
    try {
        const stations = await ensureStations();
        const box = $('mu-radio-list');
        const chips = $('mu-radio-chips');
        if (!box) return;
        let filter = '';
        let category = '';
        if (chips) {
            chips.innerHTML = '<button type="button" class="mu-chip active" data-radio-cat="">Wszystkie</button>'
                + ui.stationCategories.map((name) => `<button type="button" class="mu-chip" data-radio-cat="${esc(name)}">${esc(name)}</button>`).join('');
            chips.addEventListener('click', (event) => {
                const button = event.target.closest('[data-radio-cat]');
                if (!button) return;
                category = button.dataset.radioCat || '';
                chips.querySelectorAll('.mu-chip').forEach((chip) => chip.classList.toggle('active', chip === button));
                paint();
            });
        }
        const paint = () => {
            const needle = filter.toLowerCase();
            const visible = stations.filter((station) => {
                const text = `${station.name} ${station.city} ${station.tags}`.toLowerCase();
                return (!needle || text.includes(needle)) && (!category || station.category === category);
            });
            box.innerHTML = visible.length ? visible.map((station) => stationRowHtml(station, {
                favourite: store.radioFavorites.includes(station.id),
            })).join('') : emptyHtml('Brak stacji w tym filtrze.');
        };
        paint();
        const input = $('mu-radio-filter');
        if (input) input.addEventListener('input', () => { filter = input.value.trim(); paint(); });
        paintRadioRecents();
        paintFavourites();
    } catch (error) {
        const box = $('mu-radio-list');
        noteNetworkError();
        if (box) box.innerHTML = errorHtml(`Katalog stacji niedostępny: ${errorText(error)}`);
        logError('Radio catalog failed', errorText(error));
    }
}

export function renderRadioOffline() {
    const favourites = (ui.stations || []).filter((station) => store.radioFavorites.includes(station.id));
    els.content.innerHTML = `
        <h1 class="mu-h1">Radio</h1>
        <div class="mu-error" role="status">
            <div>Radio gra na żywo, więc potrzebuje połączenia z NAS. Wróć do sieci, żeby słuchać stacji.</div>
            <button type="button" class="mu-btn small" data-act="probe-net">Spróbuj ponownie</button>
        </div>
        ${favourites.length ? `<h2 class="mu-section-title">Ulubione</h2>${favourites.map((station) => `
            <div class="mu-row">
                <span class="mu-row-art" aria-hidden="true"></span>
                <div class="mu-row-main">
                    <div class="mu-row-title">${esc(station.name || '')}</div>
                    <div class="mu-row-sub">wymaga sieci</div>
                </div>
            </div>`).join('')}` : ''}
    `;
}

export function paintFavourites() {
    const box = $('mu-radio-fav');
    if (!box || !ui.stations) return;
    const favourites = ui.stations.filter((station) => store.radioFavorites.includes(station.id));
    if (!favourites.length) { box.innerHTML = ''; return; }
    box.innerHTML = `<h2 class="mu-section-title">Ulubione</h2>${favourites.map((station) => stationRowHtml(station, { favourite: true })).join('')}`;
}

export function paintRadioRecents() {
    const box = $('mu-radio-recent');
    if (!box || !ui.stations) return;
    const recent = store.radioRecents
        .map((id) => ui.stations.find((station) => station.id === id))
        .filter(Boolean)
        .slice(0, 5);
    box.innerHTML = recent.length
        ? `<h2 class="mu-section-title">Ostatnio słuchane</h2>${recent.map((station) => stationRowHtml(station)).join('')}`
        : '';
}

export function stationById(id) {
    return (ui.stations || []).find((station) => station.id === id)
        || (ui.searchStations || []).find((station) => station.id === id)
        || null;
}

// ── click handlers for this area (composed in wire.js) ──

export const handlers = {
    "play-station": async (target, _act, _key) => { playStation(stationById(target.dataset.station)); return; 
    },
    "station-fav": async (target, _act, _key) => { toggleFavourite(target.dataset.station); return; 
    },
};
