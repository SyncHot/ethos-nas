// EthOS Music PWA — Shared DOM helpers, row/card markup and sheet primitives.
// Split 1:1 out of music.js; behaviour is unchanged.

import { notify } from '../core/notification-center.js';
import { tkey, fmtDur, artUrl, isEpisode } from './api.js';
import * as offline from './offline.js';
import { store } from './state.js';

export const $ = (id) => document.getElementById(id);

export const els = {
    login: $('mu-login'),
    loginForm: $('mu-login-form'),
    loginError: $('mu-login-error'),
    app: $('mu-app'),
    net: $('mu-net'),
    banner: $('mu-banner'),
    install: $('mu-install'),
    menuBtn: $('mu-menu-btn'),
    menu: $('mu-menu'),
    content: $('mu-content'),
    nav: $('mu-nav'),
    mini: $('mu-mini'),
    miniArt: $('mu-mini-art'),
    miniTitle: $('mu-mini-title'),
    miniSub: $('mu-mini-sub'),
    miniPlay: $('mu-mini-play'),
    miniPrev: $('mu-mini-prev'),
    miniNext: $('mu-mini-next'),
    miniSeek: $('mu-mini-seek'),
    player: $('mu-player'),
    playerBg: $('mu-player-bg'),
    playerArt: $('mu-player-art'),
    playerTitle: $('mu-player-title'),
    playerSub: $('mu-player-sub'),
    playerLabel: $('mu-player-label'),
    pos: $('mu-pos'),
    dur: $('mu-dur'),
    seek: $('mu-seek'),
    live: $('mu-player-live'),
    like: $('mu-player-like'),
    shuffle: $('mu-shuffle'),
    repeat: $('mu-repeat'),
    play: $('mu-play'),
    sleep: $('mu-sleep'),
    sleepHint: $('mu-sleep-hint'),
    rate: $('mu-rate'),
    skipBack: $('mu-skip-back'),
    skipFwd: $('mu-skip-fwd'),
    abA: $('mu-ab-a'),
    abB: $('mu-ab-b'),
    queue: $('mu-queue'),
    queueList: $('mu-queue-list'),
    queueCount: $('mu-queue-count'),
    sheet: $('mu-sheet'),
    sheetTitle: $('mu-sheet-title'),
    sheetBody: $('mu-sheet-body'),
};

export function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}

export function toast(message, kind = 'info') {
    try { notify({ kind, message }); } catch { /* host missing */ }
}

export function errorText(error) {
    return error?.detail || error?.message || 'Operation failed';
}

export function nowGreeting() {
    const hour = new Date().getHours();
    if (hour < 12) return 'Good morning';
    if (hour < 18) return 'Good afternoon';
    return 'Good evening';
}

export function trackDuration(track) {
    return Number(track?.duration || track?.dur || 0);
}

export const LIST_CHUNK = 120;

export function htmlList(box, items, renderItem, emptyText = '') {
    if (!box) return;
    box.innerHTML = '';
    if (!items.length) { box.innerHTML = emptyHtml(emptyText); return; }
    if (typeof IntersectionObserver !== 'function') {
        box.innerHTML = items.map((item, index) => renderItem(item, index)).join('');
        hydrateCovers(box);
        return;
    }
    const sentinel = document.createElement('div');
    sentinel.className = 'mu-list-more';
    sentinel.dataset.listMore = '1';
    box.appendChild(sentinel);
    let shown = 0;
    const append = () => {
        const start = shown;
        const end = Math.min(items.length, start + LIST_CHUNK);
        const frag = document.createElement('div');
        frag.innerHTML = items.slice(start, end).map((item, offset) => renderItem(item, start + offset)).join('');
        hydrateCovers(frag);
        sentinel.before(...frag.childNodes);
        shown = end;
        if (shown >= items.length) { sentinel.remove(); observer.disconnect(); }
    };
    const observer = new IntersectionObserver((entries) => {
        if (!sentinel.isConnected) { observer.disconnect(); return; }
        if (entries.some((entry) => entry.isIntersecting)) append();
    }, { rootMargin: '600px' });
    append();
    observer.observe(sentinel);
}

export async function hydrateCovers(root = document) {
    // Skip images already resolved: re-rendering the same card must not hit
    // IndexedDB again (QA-001, tab-switch budget).
    const images = [...root.querySelectorAll('img[data-cover-key]:not([data-cover-done])')];
    if (!images.length) return;
    await Promise.all(images.map(async (img) => {
        const url = await offline.localThumb(img.dataset.coverKey).catch(() => null);
        if (!img.isConnected) return;
        img.dataset.coverDone = '1';
        if (url) img.src = url;
    }));
}

export function loadingHtml(text = 'Loading…', rows = 4) {
    const skeleton = Array.from({ length: rows }, () => `
        <div class="mu-skeleton-row" aria-hidden="true">
            <span class="mu-skeleton art"></span>
            <span class="mu-skeleton-main">
                <span class="mu-skeleton line title"></span>
                <span class="mu-skeleton line sub"></span>
            </span>
        </div>`).join('');
    return `<div role="status" aria-label="${esc(text)}">${skeleton}</div>`;
}

export function emptyHtml(text, actions = null) {
    if (!actions || !actions.length) return `<p class="mu-empty">${esc(text)}</p>`;
    const buttons = actions.map((action) => `<button type="button" class="mu-btn small" data-act="${esc(action.act)}"${action.arg ? ` data-arg="${esc(action.arg)}"` : ''}>${esc(action.label)}</button>`).join(' ');
    return `<div class="mu-empty"><div>${esc(text)}</div><div class="mu-empty-cta">${buttons}</div></div>`;
}

export function errorHtml(message, act = 'retry-view') {
    return `<div class="mu-error" role="alert">
        <div>${esc(message)}</div>
        <button type="button" class="mu-btn small" data-act="${esc(act)}">Try again</button>
    </div>`;
}

export function rowHtml(track, { sub = '', badge = '', ctx = 'search', duration = true } = {}) {
    const key = tkey(track);
    const art = artUrl(track);
    const local = offline.hasLocal(track);
    const dur = trackDuration(track);
    const badgeCls = badge?.cls ? ` ${badge.cls}` : '';
    return `
    <div class="mu-swipe" data-swipe-key="${esc(key)}" data-swipe-ctx="${esc(ctx)}">
    ${swipeActionsHtml(track, ctx)}
    <div class="mu-row idle-hidden" data-act="play-track" data-key="${esc(key)}" data-ctx="${esc(ctx)}" role="button" tabindex="0">
        ${art ? `<img class="mu-row-art" src="${esc(art)}" data-cover-key="${esc(key)}" alt="" loading="lazy" decoding="async">`
        : '<span class="mu-row-art" aria-hidden="true"></span>'}
        <div class="mu-row-main">
            <div class="mu-row-title">${esc(track.title || track.name || '')}</div>
            <div class="mu-row-sub">${esc(sub || track.artist || '')}</div>
        </div>
        ${local ? '<span class="mu-row-badge">offline</span>' : ''}
        ${badge ? `<span class="mu-row-badge${badgeCls}">${esc(badge.text)}</span>` : ''}
        ${duration && dur ? `<span class="mu-row-dur">${fmtDur(dur)}</span>` : ''}
        <button type="button" class="mu-row-more" data-act="track-menu" data-key="${esc(key)}" data-ctx="${esc(ctx)}" aria-label="Track options">⋮</button>
    </div>
    </div>`;
}

export function swipeActionsHtml(track, ctx = 'search') {
    const key = tkey(track);
    const liked = store.liked.some((item) => tkey(item) === key);
    const buttons = [
        `<button type="button" class="mu-swipe-act${liked ? ' on' : ''}" data-act="swipe-like" data-key="${esc(key)}" aria-label="Like" aria-pressed="${liked}">${liked ? '♥' : '♡'}</button>`,
        `<button type="button" class="mu-swipe-act" data-act="swipe-queue" data-key="${esc(key)}" aria-label="Add to queue">＋</button>`,
    ];
    if (ctx === 'playlist') {
        buttons.push(`<button type="button" class="mu-swipe-act danger" data-act="swipe-remove" data-key="${esc(key)}" aria-label="Remove from playlist">✕</button>`);
    } else if (ctx === 'server') {
        buttons.push(`<button type="button" class="mu-swipe-act" data-act="swipe-device" data-key="${esc(key)}" aria-label="Download to phone">↓</button>`);
    } else if (isEpisode(track)) {
        buttons.push(`<button type="button" class="mu-swipe-act" data-act="swipe-played" data-key="${esc(key)}" aria-label="Mark as played">✓</button>`);
    }
    return `<div class="mu-swipe-actions">${buttons.join('')}</div>`;
}

export function cardHtml({ image, label, sub, act, id, playlistId = '', coverKey = '' }) {
    return `
    <div class="mu-card" data-act="${esc(act)}" data-id="${esc(id || '')}" role="button" tabindex="0">
        ${image ? `<img class="mu-card-cover" src="${esc(image)}" ${coverKey ? `data-cover-key="${esc(coverKey)}"` : ''} alt="" loading="lazy" decoding="async">`
        : '<span class="mu-card-cover" aria-hidden="true"></span>'}
        <div class="mu-card-label">${esc(label || '')}</div>
        <div class="mu-card-sub">${esc(sub || '')}</div>
        ${playlistId ? `<span class="mu-card-status" data-playlist-badge="${esc(playlistId)}" hidden></span>` : ''}
    </div>`;
}

export function openSheet(title, nodes) {
    els.sheetTitle.textContent = title;
    els.sheetBody.replaceChildren(...nodes);
    els.sheet.hidden = false;
}

export function closeSheet() {
    els.sheet.hidden = true;
    els.sheetBody.replaceChildren();
}

export function promptText(title, placeholder = '') {
    return new Promise((resolve) => {
        const input = document.createElement('input');
        input.className = 'mu-sheet-input';
        input.type = 'text';
        input.placeholder = placeholder;
        // WCAG 3.3.2: the sheet title is the accessible name, not the placeholder.
        if (title) input.setAttribute('aria-label', title);
        const ok = document.createElement('button');
        ok.type = 'button';
        ok.className = 'mu-btn primary';
        ok.textContent = 'Save';
        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'mu-btn';
        cancel.textContent = 'Cancel';
        const finish = (value) => { closeSheet(); resolve(value); };
        ok.addEventListener('click', () => finish(input.value.trim()));
        cancel.addEventListener('click', () => finish(''));
        input.addEventListener('keydown', (event) => { if (event.key === 'Enter') finish(input.value.trim()); });
        openSheet(title, [input, ok, cancel]);
        setTimeout(() => input.focus(), 60);
    });
}

export function sheetButton(label, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'mu-sheet-item';
    button.textContent = label;
    button.addEventListener('click', () => { closeSheet(); onClick(); });
    return button;
}

export const FALLBACK_ART = '/static/icons/music-512.png';
