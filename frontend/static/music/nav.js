// EthOS Music PWA — View routing and the renderer registry.
// Split 1:1 out of music.js; behaviour is unchanged.

import { els, hydrateCovers } from './dom.js';
import { updateDownloadsMenu } from './menus.js';
import { ui } from './state.js';
import { updatePlaylistBadges } from './view-library.js';

// The entry (music.js) registers one render function per view; nav.js stays
// free of view imports so the dependency graph stays acyclic.
let renderers = {};

export function setRenderers(map) {
    renderers = map;
}

export function renderView() {
    setNavActive(ui.view);
    (renderers[ui.view] || renderers.home)();
    updatePlaylistBadges();
    updateDownloadsMenu();
    hydrateCovers();
}


export function navView(view) {
    if (view === 'playlist' || view === 'podcast') return view === 'playlist' ? 'library' : 'podcasts';
    return view;
}

export function setNavActive(view) {
    const active = navView(view);
    els.nav.querySelectorAll('.mu-navitem').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.view === active);
    });
}

export function go(view) {
    ui.view = view;
    if (view !== 'playlist') ui.activePlaylist = null;
    if (view !== 'podcast') ui.activePodcast = null;
    setNavActive(view);
    renderView();
    els.content.scrollTop = 0;
}
