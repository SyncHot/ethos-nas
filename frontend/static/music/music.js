// EthOS Music — standalone phone PWA at /music.
//
// The only mobile Music client: it replaces the EthOS Music Android APK. The
// desktop keeps its windowed package; both talk to the same /api/music/*
// endpoints, so likes, playlists, history and podcast subscriptions stay in
// sync across devices.
//
// Rules shared with every app: toasts come from core/notification-center.js,
// long work reports through core/progress.js, diagnostics through
// core/logger.js. Device downloads live in ./offline.js (IndexedDB Blobs);
// playback lives in ./player.js.

window.__ethosProgressNoPanel = true;

import '../core/error-reporter.js';
import { getToken } from '../core/api.js';
import { logError, setLogContext } from '../core/logger.js';
import * as offline from './offline.js';
import { authed, showApp, showLogin, startApp } from './state.js';
import { wirePublicUi } from './wire.js';

setLogContext({ app: 'music' });

if (authed() && getToken()) {
    showApp();
    startApp().catch((error) => {
        logError('Music PWA boot failed', String(error));
        showLogin('Could not load the app');
    });
} else {
    // The login form must be wired before it is shown (#263): without a
    // submit handler the browser falls back to a native GET and leaks the
    // credentials into the URL. wirePublicUi() is idempotent (ui.wired
    // guard), so the later startApp() call will not double-bind.
    wirePublicUi();
    // Expired session + no network is a normal flight mode, not a sign-out:
    // unlock the Downloads view when finished tracks are on the device.
    offline.initOffline()
        .then(() => {
            if (navigator.onLine || !offline.hasAnyDownloads()) { showLogin(); return; }
            startApp({ offlineOnly: true }).catch((error) => {
                logError('Music offline boot failed', String(error));
                showLogin('Could not load downloaded music');
            });
        })
        .catch(() => showLogin());
}
