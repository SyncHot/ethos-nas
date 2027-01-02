// EthOS NAS — global command palette (Ctrl+K / Cmd+K).
//
// 18 apps plus nine Settings sections are too many for a desktop grid: one
// search over apps and settings beats hunting through icons. The palette is
// built from the same registry the desktop uses, so a new app appears here
// automatically. Styling lives in `static/css/ethos-ui.css` (`.cmdk-*`) — no
// injected <style>, no new window globals.

import { getRegistry } from './registry.js';
import { getAppIcon } from './app-icons.js';
import { ICON_SIZES, uiIcon } from './icons.js';
import { escapeAttr, escapeHtml } from './utils.js';
import { openAppAt } from './app-links.js';
import { getActions } from './action-registry.js';
import { t } from './i18n.js';

// Mirrors Settings' rail (apps/settings.js SECTIONS). Kept as plain data so the
// palette never imports the whole Settings module; the guard test asserts the
// ids still exist.
const SETTINGS_SECTIONS = [
    ['system', 'settings.section.system', 'settings.section.system.subtitle'],
    ['power', 'settings.section.power', 'settings.section.power.subtitle'],
    ['users', 'settings.section.users', 'settings.section.users.subtitle'],
    ['groups', 'settings.section.groups', 'settings.section.groups.subtitle'],
    ['appearance', 'settings.section.appearance', 'settings.section.appearance.subtitle'],
    ['language', 'settings.section.language', 'settings.section.language.subtitle'],
    ['about', 'settings.section.about', 'settings.section.about.subtitle'],
];

const MAX_RENDERED = 40;
const RECENT_KEY = 'ethos.cmdk.recent';

let _root = null;
let _input = null;
let _list = null;
let _commands = [];
let _filtered = [];
let _active = 0;
let _isOpen = false;
let _lastFocused = null;
let _docKeyHandler = null;

const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

function _loadRecent() {
    try {
        const raw = localStorage.getItem(RECENT_KEY);
        if (!raw) return [];
        const arr = JSON.parse(raw);
        return Array.isArray(arr) ? arr.slice(0, 8) : [];
    } catch {
        return [];
    }
}

function _saveRecent(id) {
    try {
        const recent = _loadRecent();
        const filtered = recent.filter(r => r !== id);
        filtered.unshift(id);
        localStorage.setItem(RECENT_KEY, JSON.stringify(filtered.slice(0, 8)));
    } catch { /* ignore */ }
}

// `fallbackGlyph` is a core/icons.js key used when the app has no branded
// tile (#229: decorative emoji are gone from shell chrome).
function _iconTile(appId, fallbackGlyph) {
    const icon = getAppIcon(appId, 16);
    if (!icon) return `<span class="cmdk-icon cmdk-icon-emoji" aria-hidden="true">${uiIcon(fallbackGlyph || 'play', ICON_SIZES.xl)}</span>`;
    return `<span class="cmdk-icon" style="background:${icon.gradient}" aria-hidden="true">${icon.svg}</span>`;
}

function _buildCommands() {
    const commands = [];
    const registry = getRegistry();
    for (const [id, app] of Object.entries(registry)) {
        commands.push({
            id: `app:${id}`,
            keywords: `app ${id}`,
            title: app.title,
            subtitle: t('cmdk.subtitle.application'),
            icon: _iconTile(id, app.icon),
            run: () => window.openApp?.(id),
        });
    }
    // Registered actions (core + packages)
    const actions = getActions();
    for (const act of actions) {
        commands.push({
            id: act.id,
            keywords: act.keywords,
            title: act.title,
            subtitle: act.subtitle || t('cmdk.subtitle.action'),
            icon: act.icon || _iconTile('action', 'play'),
            run: act.run,
        });
    }
    // Built-in actions
    commands.push({
        id: 'action:search',
        keywords: 'search files find',
        title: t('cmdk.search_files'),
        subtitle: t('cmdk.search_files_hint'),
        icon: _iconTile('search', 'search'),
        run: () => window.openApp?.('search'),
    });
    commands.push({
        id: 'action:logs',
        keywords: 'logs journal diagnostics error',
        title: t('cmdk.open_logs'),
        subtitle: t('cmdk.open_logs_hint'),
        icon: _iconTile('logs', 'fileText'),
        run: () => window.openApp?.('logs'),
    });
    commands.push({
        id: 'action:trash-empty',
        keywords: 'trash empty delete',
        title: t('cmdk.empty_trash'),
        subtitle: t('cmdk.empty_trash_hint'),
        icon: _iconTile('trash', 'trash'),
        run: () => {
            try {
                const ev = new CustomEvent('ethos-trash-empty');
                window.dispatchEvent(ev);
            } catch {}
        },
    });
    commands.push({
        id: 'action:desktop-refresh',
        keywords: 'desktop refresh icons reload',
        title: t('cmdk.refresh_desktop'),
        subtitle: t('cmdk.refresh_desktop_hint'),
        icon: _iconTile('overview', 'refresh'),
        run: () => {
            try { window.refreshDesktopIcons?.(); } catch {}
        },
    });
    for (const [section, labelKey, hintKey] of SETTINGS_SECTIONS) {
        const label = t(labelKey);
        commands.push({
            id: `settings:${section}`,
            keywords: `settings ${section} ${label}`,
            title: t('cmdk.settings', { label }),
            subtitle: t(hintKey),
            icon: _iconTile('settings', 'wrench'),
            run: () => openAppAt('settings', section),
        });
    }
    // Recent items first
    const recentIds = _loadRecent();
    const recent = recentIds.map(id => commands.find(c => c.id === id)).filter(Boolean);
    const rest = commands.filter(c => !recentIds.includes(c.id));
    return [...recent, ...rest];
}

function _filter(query) {
    const term = String(query || '').trim().toLowerCase();
    if (!term) return _commands;
    return _commands.filter((command) =>
        `${command.title} ${command.subtitle} ${command.keywords}`.toLowerCase().includes(term));
}

function _paint() {
    if (!_list) return;
    _active = Math.min(_active, Math.max(0, _filtered.length - 1));
    if (!_filtered.length) {
        // pi-lens-ignore: no-inner-html-js -- translated text escaped
        _list.innerHTML = `<div class="cmdk-empty">${escapeHtml(t('cmdk.empty'))}</div>`;
        return;
    }
    _list.innerHTML = _filtered.slice(0, MAX_RENDERED).map((command, index) => `
        <button type="button" class="cmdk-item${index === _active ? ' active' : ''}"
                data-command-index="${index}" role="option" aria-selected="${index === _active}">
            ${command.icon}
            <span class="cmdk-text"><span>${escapeHtml(command.title)}</span>
            <small>${escapeHtml(command.subtitle || '')}</small></span>
        </button>`).join('');
    _list.querySelectorAll('[data-command-index]').forEach((button) => {
        button.addEventListener('click', () => _run(Number(button.dataset.commandIndex)));
        button.addEventListener('mousemove', () => {
            const index = Number(button.dataset.commandIndex);
            if (index === _active) return;
            _active = index;
            _list.querySelectorAll('[data-command-index]').forEach((el) => {
                const isActive = Number(el.dataset.commandIndex) === _active;
                el.classList.toggle('active', isActive);
                el.setAttribute('aria-selected', String(isActive));
            });
        });
    });
}

function _run(index) {
    const command = _filtered[index];
    if (!command) return;
    closeCommandPalette();
    try {
        command.run();
    } catch (err) {
        console.error('[ethos] command failed:', err);
    }
    if (command && command.id) {
        _saveRecent(command.id);
    }
}

function _onInput() {
    _filtered = _filter(_input.value);
    _active = 0;
    _paint();
}

function _onKey(event) {
    if (!_isOpen) return;
    if (event.key === 'Escape') { event.preventDefault(); closeCommandPalette(); return; }
    if (event.key === 'ArrowDown') { event.preventDefault(); _active = Math.min(_active + 1, Math.min(_filtered.length, MAX_RENDERED) - 1); _paint(); return; }
    if (event.key === 'ArrowUp') { event.preventDefault(); _active = Math.max(_active - 1, 0); _paint(); return; }
    if (event.key === 'Enter') { event.preventDefault(); _run(_active); }
}

function _ensureDom() {
    if (_root) return;
    _root = document.createElement('div');
    _root.className = 'cmdk-backdrop';
    _root.setAttribute('data-testid', 'command-palette');
    _root.setAttribute('role', 'dialog');
    _root.setAttribute('aria-modal', 'true');
    _root.setAttribute('aria-label', t('cmdk.label'));
    _root.style.display = 'none';
    // pi-lens-ignore: no-inner-html-js -- static palette template, translated labels escaped
    _root.innerHTML = `<div class="cmdk-panel">
        <input class="cmdk-input" data-testid="command-input" type="search" autocomplete="off"
               spellcheck="false" placeholder="${escapeAttr(t('cmdk.search_placeholder'))}" aria-label="${escapeAttr(t('cmdk.search_aria'))}">
        <div class="cmdk-list" data-testid="command-list" role="listbox" aria-label="${escapeAttr(t('cmdk.commands_aria'))}"></div>
    </div>`;
    document.body.appendChild(_root);

    _input = _root.querySelector('.cmdk-input');
    _list = _root.querySelector('.cmdk-list');
    _input.addEventListener('input', _onInput);
    _input.addEventListener('keydown', _onKey);
    _root.addEventListener('mousedown', (event) => { if (event.target === _root) closeCommandPalette(); });
}

export function openCommandPalette() {
    _ensureDom();
    _commands = _buildCommands();
    _filtered = _commands;
    _active = 0;
    _isOpen = true;
    _root.style.display = 'flex';
    _input.value = '';
    _paint();
    _lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setTimeout(() => _input?.focus(), 0);
    if (!_docKeyHandler) {
        _docKeyHandler = (e) => {
            if (!_isOpen) return;
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeCommandPalette(); return; }
            if (e.key === 'Tab') {
                const panel = _root.querySelector('.cmdk-panel');
                if (!panel) return;
                const items = [...panel.querySelectorAll(FOCUSABLE)].filter(el => el.offsetParent !== null || el === document.activeElement);
                if (!items.length) return;
                const first = items[0];
                const last = items[items.length - 1];
                if (e.shiftKey && (document.activeElement === first || !panel.contains(document.activeElement))) {
                    e.preventDefault(); last.focus();
                } else if (!e.shiftKey && document.activeElement === last) {
                    e.preventDefault(); first.focus();
                }
                return;
            }
        };
        document.addEventListener('keydown', _docKeyHandler, true);
    }
}

export function closeCommandPalette() {
    if (!_root) return;
    _isOpen = false;
    _root.style.display = 'none';
    const back = _lastFocused;
    _lastFocused = null;
    if (back && back.isConnected) {
        setTimeout(() => { back.focus(); }, 0);
    }
}

export function isCommandPaletteOpen() { return _isOpen; }

/** Bind the global shortcut once (called from app.js bootstrap). */
export function initCommandPalette() {
    if (document.body.dataset.cmdkBound === '1') return;
    document.body.dataset.cmdkBound = '1';
    document.addEventListener('keydown', (event) => {
        const key = String(event.key || '').toLowerCase();
        if (!(key === 'k' && (event.ctrlKey || event.metaKey) && !event.altKey)) return;
        // Ctrl+K belongs to readline inside the terminal.
        if (event.target instanceof Element && event.target.closest('.xterm')) return;
        if (event.target instanceof Element && event.target.closest('input, textarea, [contenteditable="true"]') && !_isOpen) return;
        event.preventDefault();
        if (_isOpen) closeCommandPalette(); else openCommandPalette();
    });
}
