// EthOS Music PWA — Global UI wiring (wirePublicUi) and the data-act click dispatcher.
// Split 1:1 out of music.js; behaviour is unchanged.

import { logWarn } from '../core/logger.js';
import { engine } from './player.js';
import { fmtDur } from './api.js';
import * as offline from './offline.js';
import { saveQueueAsPlaylist, toggleLike } from './actions.js';
import { $, closeSheet, els, toast } from './dom.js';
import { bindSwipe, bindSwipeRows, swipeAction } from './gestures.js';
import { go, renderView, setRenderers } from './nav.js';
import { applyTheme, cycleTheme, probeNet, setNetState, themePref } from './net.js';
import { openPlaylistById } from './playback.js';
import { SKIP_BACK_S, SKIP_FWD_S, closePlayer, cycleRate, openPlayer, openSleepSheet, paintLoopChips, renderQueue, updateMini, updatePlayer } from './player-ui.js';
import { loadState, login, logout, refreshLibrary, ui } from './state.js';
import { paintDownloadList, renderDownloads, renderMaintenance } from './view-downloads.js';
import { renderHome } from './view-home.js';
import { loadServerLibrary, paintPlaylistTracks, paintServerList, renderLibrary, renderPlaylistDetail } from './view-library.js';
import { openPodcast, renderPodcastDetail, renderPodcasts } from './view-podcasts.js';
import { renderRadio } from './view-radio.js';
import { renderSearch, runSearch } from './view-search.js';
import { openAbout, renderDiagnostics, renderSettings } from './view-settings.js';
import { handlers as netHandlers } from './net.js';
import { handlers as stateHandlers } from './state.js';
import { handlers as homeHandlers } from './view-home.js';
import { handlers as searchHandlers } from './view-search.js';
import { handlers as libraryHandlers } from './view-library.js';
import { handlers as podcastsHandlers } from './view-podcasts.js';
import { handlers as radioHandlers } from './view-radio.js';
import { handlers as downloadsHandlers } from './view-downloads.js';
import { handlers as settingsHandlers } from './view-settings.js';
import { handlers as menusHandlers } from './menus.js';
import { handlers as playbackHandlers } from './playback.js';
import { handlers as playerUiHandlers } from './player-ui.js';
import { handlers as actionsHandlers } from './actions.js';

// ── click dispatcher ───────────────────────────────────────────────────────
// onContentClick used to be one ~400-line if/else chain. Each action body now
// lives with the module that owns its area and is exported as `handlers`;
// the maps are composed here explicitly (no dynamic registration).

const LOCAL_HANDLERS = {
    'retry-view': async (_target, _act, _key) => {
        if (ui.view === 'search' && ui.searchState?.query) runSearch(ui.searchState.query, { record: false });
        else if (ui.libTab === 'server' && ui.view === 'library') loadServerLibrary({ reset: true }).catch(() => {});
        else renderView();
    },
    'go': (target, _act, _key) => go(target.dataset.view),
    'suggest': (target, _act, _key) => {
        const type = target.dataset.type;
        if (type === 'playlist') { openPlaylistById(target.dataset.id); return; }
        if (type === 'podcast') { openPodcast(target.dataset.id); return; }
        const query = target.dataset.title || '';
        runSearch(query);
    },
    'install-app': (_target, _act, _key) => {
        if (ui.installPrompt) els.install.click();
        else toast('Użyj menu przeglądarki → „Dodaj do ekranu głównego”', 'info');
    },
    'back': (_target, _act, _key) => {
        if (ui.view === 'maintenance' || ui.view === 'diagnostics') go('settings');
        else if (ui.view === 'playlist') go('library');
        else if (ui.view === 'podcast') go('podcasts');
        else go('home');
    },
};

// Composed lazily on the first click: state.js imports wirePublicUi from this
// module (startApp wires the UI), so at module-evaluation time state.js is
// still mid-evaluation and its `handlers` const would be in the TDZ.
let _handlerMap = null;
function handlerMap() {
    if (!_handlerMap) {
        _handlerMap = {
    ...netHandlers,
    ...stateHandlers,
    ...homeHandlers,
    ...searchHandlers,
    ...libraryHandlers,
    ...podcastsHandlers,
    ...radioHandlers,
    ...downloadsHandlers,
    ...settingsHandlers,
    ...menusHandlers,
    ...playbackHandlers,
    ...playerUiHandlers,
    ...actionsHandlers,
            ...LOCAL_HANDLERS,
        };
    }
    return _handlerMap;
}

async function onContentClick(event) {
    const target = event.target.closest('[data-act]');
    if (!target) return;
    const act = target.dataset.act;
    const key = target.dataset.key || '';
    if (act.startsWith('swipe-')) { swipeAction(act, key); return; }
    const handler = handlerMap()[act];
    if (handler) await handler(target, act, key);
}

// Renderer registry for nav.renderView — same views as the old switch.
setRenderers({
    home: renderHome,
    search: renderSearch,
    podcasts: renderPodcasts,
    radio: renderRadio,
    library: renderLibrary,
    downloads: renderDownloads,
    settings: renderSettings,
    maintenance: renderMaintenance,
    diagnostics: renderDiagnostics,
    playlist: renderPlaylistDetail,
    podcast: renderPodcastDetail,
});


export function wirePublicUi() {
    if (ui.wired) return;
    ui.wired = true;
    bindSwipeRows(els.content);
    bindSwipeRows(els.queueList);
    // nav
    els.nav.addEventListener('click', (event) => {
        const button = event.target.closest('[data-view]');
        if (!button) return;
        if (ui.localOnly && !['downloads', 'settings'].includes(button.dataset.view)) {
            toast('Offline — dostępne są pobrane utwory.', 'info');
            return;
        }
        go(button.dataset.view);
    });
    // content actions
    els.content.addEventListener('click', onContentClick);
    // Two views filter in place: rebuilding them on every keystroke would steal
    // the caret and (for downloads) restart the row repaint loop.
    els.content.addEventListener('input', (event) => {
        if (event.target.id === 'mu-dl-search') { ui.dlQuery = event.target.value.trim(); paintDownloadList(); return; }
        if (event.target.id === 'mu-pl-search') { ui.plQuery = event.target.value; paintPlaylistTracks(); return; }
        if (event.target.id === 'mu-server-search') { ui.server.query = event.target.value.trim(); paintServerList(); }
    });
    els.content.addEventListener('change', (event) => {
        if (event.target.id === 'mu-dl-sort') { ui.dlSort = event.target.value; paintDownloadList(); }
    });
    els.content.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            const target = event.target.closest('[data-act]');
            if (target) { event.preventDefault(); onContentClick(event); }
        }
    });
    // menu
    els.menuBtn.addEventListener('click', () => {
        const open = els.menu.hidden;
        els.menu.hidden = !open;
        els.menuBtn.setAttribute('aria-expanded', String(open));
    });
    els.menu.addEventListener('click', (event) => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        els.menu.hidden = true;
        els.menuBtn.setAttribute('aria-expanded', 'false');
        if (action === 'downloads') go('downloads');
        else if (action === 'maintenance') go('maintenance');
        else if (action === 'diagnostics') go('diagnostics');
        else if (action === 'theme') cycleTheme();
        else if (action === 'about') openAbout();
        else if (action === 'logout') logout();
    });
    // mini player
    els.mini.addEventListener('click', (event) => {
        if (event.target.closest('button, input')) return;
        openPlayer();
    });
    els.miniPlay.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.toggle();
        updateMini();
    });
    els.miniPrev?.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.prev();
    });
    els.miniNext?.addEventListener('click', (event) => {
        event.stopPropagation();
        engine.next();
    });
    els.miniSeek?.addEventListener('input', () => {
        const dur = engine.audio.duration || 0;
        if (dur) engine.seek((Number(els.miniSeek.value) / 1000) * dur);
    });
    // swipe up on the mini player opens it; swipe down closes the player
    bindSwipe(els.mini, { onUp: openPlayer });
    bindSwipe(els.player, { onDown: closePlayer, ignore: '#mu-queue, .mu-sheet, input' });
    // full player
    $('mu-player-close').addEventListener('click', closePlayer);
    els.play.addEventListener('click', () => { engine.toggle(); updatePlayer(); });
    $('mu-prev').addEventListener('click', () => engine.prev());
    $('mu-next').addEventListener('click', () => engine.next());
    els.shuffle.addEventListener('click', () => { engine.toggleShuffle(); updatePlayer(); });
    els.repeat.addEventListener('click', () => { engine.cycleRepeat(); updatePlayer(); });
    els.like.addEventListener('click', () => { if (engine.current) toggleLike(engine.current); });
    els.sleep.addEventListener('click', openSleepSheet);
    els.rate?.addEventListener('click', cycleRate);
    els.skipBack?.addEventListener('click', () => {
        engine.seek(Math.max(0, (engine.audio.currentTime || 0) - SKIP_BACK_S));
    });
    els.skipFwd?.addEventListener('click', () => {
        engine.seek((engine.audio.currentTime || 0) + SKIP_FWD_S);
    });
    els.abA?.addEventListener('click', () => {
        ui.markerA = engine.audio.currentTime || 0;
        toast(`Punkt A: ${fmtDur(ui.markerA)}`);
        paintLoopChips();
    });
    els.abB?.addEventListener('click', () => {
        if (engine.abLoop) {
            engine.clearLoop();
            ui.markerA = null;
            toast('Zapętlenie A–B wyłączone');
            paintLoopChips();
            return;
        }
        const end = engine.audio.currentTime || 0;
        if (ui.markerA == null) { toast('Najpierw ustaw punkt A', 'warning'); return; }
        if (end <= ui.markerA + 1) { toast('Punkt B musi być później niż A', 'warning'); return; }
        engine.setLoop(ui.markerA, end);
        toast(`Zapętlam ${fmtDur(ui.markerA)}–${fmtDur(end)}`);
        paintLoopChips();
    });
    els.seek.addEventListener('input', () => {
        const dur = engine.audio.duration || 0;
        if (dur) engine.seek((Number(els.seek.value) / 1000) * dur);
    });
    $('mu-queue-btn').addEventListener('click', () => {
        els.queue.hidden = !els.queue.hidden;
        if (!els.queue.hidden) renderQueue();
    });
    $('mu-queue-close').addEventListener('click', () => { els.queue.hidden = true; });
    $('mu-queue-save')?.addEventListener('click', saveQueueAsPlaylist);
    $('mu-queue-clear')?.addEventListener('click', () => {
        engine.clearQueue();
        renderQueue();
        closePlayer();
    });
    els.queueList.addEventListener('click', (event) => {
        const remove = event.target.closest('[data-act="queue-remove"]');
        if (remove) {
            event.stopPropagation();
            engine.removeAt(Number(remove.dataset.index));
            renderQueue();
            return;
        }
        const up = event.target.closest('[data-act="queue-up"]');
        if (up) {
            event.stopPropagation();
            const index = Number(up.dataset.index);
            engine.moveAt(index, index - 1);
            renderQueue();
            return;
        }
        const down = event.target.closest('[data-act="queue-down"]');
        if (down) {
            event.stopPropagation();
            const index = Number(down.dataset.index);
            engine.moveAt(index, index + 1);
            renderQueue();
            return;
        }
        const row = event.target.closest('[data-index]');
        if (row) { engine.jumpTo(Number(row.dataset.index)); renderQueue(); }
    });
    // sheet
    els.sheet.addEventListener('click', (event) => {
        if (event.target.closest('[data-close="sheet"]')) closeSheet();
    });
    // login / online / install / theme
    els.loginForm.addEventListener('submit', login);
    window.addEventListener('online', () => {
        setNetState('online');
        if (ui.localOnly) { location.reload(); return; }
        offline.resumeServerErrors();
        loadState().then(renderView);
    });
    window.addEventListener('offline', () => setNetState('offline'));
    window.addEventListener('popstate', () => {
        if (ui.view === 'playlist') go('library');
        else if (ui.view === 'podcast') go('podcasts');
        else closePlayer();
    });
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
            offline.resumeServerErrors();
            if (!ui.localOnly) { refreshLibrary(); probeNet().catch(() => {}); }
        }
    });
    window.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        if (!els.player.hidden) { closePlayer(); return; }
        if (!els.sheet.hidden) closeSheet();
    });
    if (window.matchMedia) {
        try {
            window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
                if (themePref() === 'auto') applyTheme('auto');
            });
        } catch { /* older engine */ }
    }
    window.addEventListener('beforeinstallprompt', (event) => {
        event.preventDefault();
        ui.installPrompt = event;
        els.install.hidden = false;
    });
    els.install.addEventListener('click', async () => {
        if (!ui.installPrompt) return;
        ui.installPrompt.prompt();
        try { await ui.installPrompt.userChoice; } catch { /* ignore */ }
        ui.installPrompt = null;
        els.install.hidden = true;
    });
    if ('serviceWorker' in navigator && window.isSecureContext) {
        navigator.serviceWorker.register('/sw.js').catch((error) => logWarn('SW registration failed', String(error)));
    }
    if (window.matchMedia('(display-mode: standalone)').matches) els.install.hidden = true;
}
