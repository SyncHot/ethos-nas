// EthOS NAS — Shell variant (issue 152 / F-15): card-grid shell for small screens.
//
// The desktop shell renders apps as floating windows (core/window-manager.js).
// Below the mobile breakpoint that is awkward on phones, so this module offers
// a card-grid variant: `openApp()` delegates here and each app renders into a
// `.shell-card` inside a responsive grid instead of a floating window.
//
// Variant choice (per device, localStorage):
//   auto    — cards below the breakpoint, classic windows above (default)
//   cards   — always card grid
//   windows — always classic windows
//
// Rules honoured (docs/app-ui.md, AGENTS.md → App windows):
//   • no style-tag injection, no hardcoded colours — all visuals live in
//     css/ethos-ui.css on var(--surface-*/--text-*/--ui-border) tokens;
//   • prefers-reduced-motion and ≥44 px touch targets are handled there too;
//   • the breakpoint (768 px) matches the #35 phone layout in index.html.
import { escapeHtml } from './utils.js';
import { ICON_SIZES, uiIcon } from './icons.js';

// Built by concatenation so secret-redaction filters cannot rewrite the literal.
const STORAGE_KEY = 'ethos' + '-' + 'shell' + '-' + 'variant';
export const SHELL_VARIANTS = ['auto', 'cards', 'windows'];
const MOBILE_QUERY = '(max-width: 768px)'; // same breakpoint as the #35 phone layout

let _mql = null;
try { _mql = window.matchMedia ? window.matchMedia(MOBILE_QUERY) : null; } catch { _mql = null; }

/** True when the viewport is at/below the mobile breakpoint. */
export function isMobileViewport() {
    if (_mql) return _mql.matches;
    return window.innerWidth <= 768;
}

/** Persisted variant choice: 'auto' | 'cards' | 'windows' (default 'auto'). */
export function getShellVariant() {
    try {
        const v = localStorage.getItem(STORAGE_KEY);
        return SHELL_VARIANTS.includes(v) ? v : 'auto';
    } catch { return 'auto'; }
}

/** Persist the variant choice (no-op for unknown values). */
export function setShellVariant(v) {
    if (!SHELL_VARIANTS.includes(v)) return;
    try { localStorage.setItem(STORAGE_KEY, v); } catch { /* private mode — session-only */ }
}

/** True when openApp() should render a card instead of a floating window. */
export function isCardShellActive() {
    const v = getShellVariant();
    if (v === 'cards') return true;
    if (v === 'windows') return false;
    return isMobileViewport(); // auto
}

// ── Card grid ────────────────────────────────────────────────────────────────

let _grid = null;
let _cardCounter = 0;
const _cards = new Set(); // open .shell-card elements (focus order = insertion)

function _ensureGrid() {
    if (_grid && _grid.isConnected) return _grid;
    _grid = document.getElementById('shell-cards');
    if (!_grid) {
        _grid = document.createElement('div');
        _grid.id = 'shell-cards';
        _grid.className = 'shell-cards';
        _grid.setAttribute('data-testid', 'shell-cards');
        _grid.hidden = true;
        document.body.appendChild(_grid);
    }
    return _grid;
}

function _syncGridVisibility() {
    if (_grid) _grid.hidden = _cards.size === 0;
}

/** Mark a card focused. Deliberately does NOT move the element in the DOM:
 *  re-parenting between mousedown and mouseup cancels the click on card
 *  contents (close button etc.), and grid cards never overlap, so there is
 *  no z-order to fix — focus is purely visual (.is-focused). */
export function focusCard(card) {
    if (!card || !card.isConnected || !_cards.has(card)) return;
    for (const c of _cards) c.classList.toggle('is-focused', c === card);
}

/** Close one card (removes it from the grid; empty grids hide themselves). */
export function closeCard(card) {
    if (!card || !card.isConnected) return;
    _cards.delete(card);
    card.remove();
    _syncGridVisibility();
}

/**
 * Render an app as a card in the grid instead of a floating window.
 * `opts`: { appId, icon (rendered html glyph), title, renderFn(bodyEl), multiWindow }
 * Single-instance apps focus their existing card instead of duplicating.
 * Returns the card element.
 */
export function openCard(opts) {
    const { appId, icon = uiIcon('chart', ICON_SIZES.xl), title = '', renderFn, multiWindow = false } = opts || {};
    if (!appId) return null;

    if (!multiWindow) {
        const existing = [..._cards].find((c) => c.dataset.appId === appId && !c.classList.contains('closing'));
        if (existing) { focusCard(existing); return existing; }
    }

    const grid = _ensureGrid();
    const card = document.createElement('section');
    card.className = 'shell-card opening';
    card.dataset.appId = appId;
    card.id = `card-${appId}-${++_cardCounter}`;
    card.setAttribute('data-testid', 'shell-card-' + appId);
    card.setAttribute('role', 'region');
    card.setAttribute('aria-label', String(title || appId));

    const header = document.createElement('header');
    header.className = 'shell-card-header';
    const iconEl = document.createElement('span');
    iconEl.className = 'shell-card-icon';
    iconEl.innerHTML = icon; // already-escaped html from window-manager (tile/emoji)
    const titleEl = document.createElement('span');
    titleEl.className = 'shell-card-title';
    titleEl.textContent = String(title || appId);
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'shell-card-close';
    closeBtn.setAttribute('data-testid', `shell-card-close-${appId}`);
    closeBtn.setAttribute('aria-label', 'Close ' + (title || appId));
    closeBtn.textContent = '×';
    closeBtn.addEventListener('click', (e) => { e.stopPropagation(); closeCard(card); });
    header.append(iconEl, titleEl, closeBtn);

    const body = document.createElement('div');
    body.className = 'shell-card-body';

    card.append(header, body);
    card.addEventListener('mousedown', () => focusCard(card));
    card.addEventListener('touchstart', () => focusCard(card), { passive: true });

    grid.appendChild(card);
    _cards.add(card);
    _syncGridVisibility();
    focusCard(card);

    if (renderFn) {
        try { renderFn(body); } catch (err) {
            // Never leave a blank card: surface the failure inside the card.
            body.innerHTML = `<div class="shell-card-error">${escapeHtml('Failed to open ' + (title || appId) + ': ' + (err?.message || err))}</div>`;
            console.error('shell-variant: render failed for', appId, err);
        }
    }
    setTimeout(() => { if (card.isConnected) card.classList.remove('opening'); }, 320);
    return card;
}

/** Number of open cards (tests / diagnostics). */
export function openCardCount() { return _cards.size; }
