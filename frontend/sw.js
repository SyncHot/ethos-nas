/* EthOS NAS — service worker (TODO.md P3-14).
 *
 * Deliberately conservative: this app ships unhashed ES modules and relies on
 * `Cache-Control: no-cache` revalidation (see `frontend_cache_middleware`), so a
 * cache-first worker would happily serve last week's code. Strategy here is
 * NETWORK-FIRST for everything it touches:
 *
 *   • online  — the network answer wins (same bytes as without the worker),
 *               and the response is stored for the offline case;
 *   • offline — the cached copy answers; navigations fall back to the shell so
 *               the user sees EthOS instead of a browser error page.
 *
 * Never touched: non-GET requests, other origins (Tailwind/xterm CDNs), `/api/*`,
 * websockets, `Range` requests (media streaming), and any URL carrying a token
 * in the query string.
 *
 * Offline downloads are the one deliberate exception: `/__media/<id>` is served
 * from the dedicated `ethos-media-v1` cache (written by /videos), including
 * synthesised 206 responses for Range requests. `/__books/<id>` does the same
 * for the Books PWA (audiobooks, EPUB, PDF) from `ethos-books-v1`. Those caches
 * are never pruned by a shell update.
 *
 * Bump CACHE_VERSION when the shell URLs change; old caches are pruned on
 * activate.
 */

const CACHE_VERSION = 'ethos-shell-v16';
const MEDIA_CACHE = 'ethos-media-v1';
const MEDIA_PREFIX = '/__media/';
const BOOKS_CACHE = 'ethos-books-v1';
const BOOKS_PREFIX = '/__books/';

// Background Fetch results. The page hands a download to the browser
// (core/background-download.js); on `backgroundfetchsuccess` this worker writes
// the bytes into the target store and records the outcome here, so an app that
// was closed (or killed) can reconcile its rows on the next start.
const BG_RESULTS_DB = 'ethos-bg-downloads';
const BG_RESULTS_STORE = 'results';
const BG_RESULT_CAP = 200;
const BG_CACHES = new Set([MEDIA_CACHE, BOOKS_CACHE]);
const BG_IDB = new Map([['ethos-music-db', new Set(['blobs'])]]);
const BG_PATHS = { videos: '/videos', books: '/books', music: '/music' };
const SHELL_URLS = [
    '/',
    '/manifest.webmanifest',
    '/static/icons/icon-192.png',
    '/static/icons/icon-512.png',
    // Terminal app: xterm.js is vendored locally (no CDN) so the shell works
    // offline too — precache it with the desktop shell.
    '/static/vendor/xterm/xterm.css',
    '/static/vendor/xterm/xterm.js',
    '/static/vendor/xterm/addon-fit.js',
    // i18n index + catalogs + core runtime are precached so installed PWAs
    // open in the last chosen language even with no network at all.
    '/static/locales/index.json',
    '/static/locales/en.json',
    '/static/locales/pl.json',
    '/static/core/i18n.js',
    '/static/core/logger.js',
    // Sticky Notes PWA: the standalone capture page and its shell. The module
    // graph below `/static/notes/` is cached on first visit by the fetch
    // handler, so an installed PWA opens offline after one online load.
    '/notes',
    '/notes/',
    '/manifest-notes.webmanifest',
    '/static/css/tokens.css',
    '/static/css/notes.css',
    '/static/notes/notes.js',
    '/static/icons/notes-192.png',
    '/static/icons/notes-512.png',
    '/static/icons/notes-maskable-512.png',
    '/static/icons/notes-apple-touch-icon.png',
    // Videos PWA (offline library + downloads).
    '/videos',
    '/videos/',
    '/manifest-videos.webmanifest',
    '/static/css/videos.css',
    '/static/videos/videos.js',
    '/static/videos/offline.js',
    '/static/vendor/hls.min.js',
    '/static/icons/videos-192.png',
    '/static/icons/videos-512.png',
    '/static/icons/videos-maskable-512.png',
    '/static/icons/videos-apple-touch-icon.png',
    // Music PWA (the phone player; the APK channel is retired). Its own module
    // graph below /static/music/ is cached on first visit by the fetch handler.
    '/music',
    '/music/',
    '/manifest-music.webmanifest',
    '/static/css/music.css',
    '/static/music/api.js',
    '/static/music/audio-store.js',
    '/static/music/offline.js',
    '/static/music/player.js',
    '/static/music/music.js',
    '/static/music/actions.js',
    '/static/music/dom.js',
    '/static/music/gestures.js',
    '/static/music/menus.js',
    '/static/music/nav.js',
    '/static/music/net.js',
    '/static/music/perf.js',
    '/static/music/playback.js',
    '/static/music/player-ui.js',
    '/static/music/state.js',
    '/static/music/wire.js',
    '/static/music/view-downloads.js',
    '/static/music/view-home.js',
    '/static/music/view-library.js',
    '/static/music/view-podcasts.js',
    '/static/music/view-radio.js',
    '/static/music/view-search.js',
    '/static/music/view-settings.js',
    // Core modules the standalone music page imports. The desktop shell is
    // never loaded there, so without these an offline start serves the page but
    // no script runs (the module graph would only be cached after a controlled
    // visit, and the first visit happens before the worker takes over).
    '/static/core/api.js',
    '/static/core/logger.js',
    '/static/core/error-reporter.js',
    '/static/core/background-download.js',
    '/static/core/notification-center.js',
    '/static/core/progress.js',
    '/static/css/progress.css',
    '/static/core/utils.js',
    '/static/core/icons.js',
    '/static/core/poller.js',
    '/static/core/ws.js',
    '/static/core/osc52-clipboard.js',
    '/static/core/window-manager.js',
    '/static/core/shell-variant.js',
    '/static/core/terminal-paste-image.js',
    '/static/core/modal.js',
    '/static/core/app-icons.js',
    '/static/icons/music-192.png',
    '/static/icons/music-512.png',
    '/static/icons/music-maskable-512.png',
    '/static/icons/music-apple-touch-icon.png',
    // Books PWA (audiobooks in the background, EPUB/PDF, offline downloads).
    // The readers are vendored in the core so an installed app can open a
    // downloaded book with no network at all.
    '/books',
    '/books/',
    '/manifest-books.webmanifest',
    '/static/css/books.css',
    '/static/books/api.js',
    '/static/books/offline.js',
    '/static/books/player.js',
    '/static/books/epub.js',
    '/static/books/pdf.js',
    '/static/books/books.js',
    '/static/vendor/jszip.min.js',
    '/static/vendor/epub.min.js',
    '/static/vendor/pdf.min.js',
    '/static/vendor/pdf.worker.min.js',
    '/static/icons/books-192.png',
    '/static/icons/books-512.png',
    '/static/icons/books-maskable-512.png',
    '/static/icons/books-apple-touch-icon.png',
    // Terminal PWA (issue #4): page, manifest, styles and app graph. The xterm
    // vendor files and the core modules above are shared with the desktop app
    // and the other PWAs, so they are already precached.
    '/terminal',
    '/terminal/',
    '/manifest-terminal.webmanifest',
    '/static/css/terminal.css',
    '/static/terminal/terminal.js',
    '/static/terminal/completion.js',
    '/static/terminal/suggest.js',
    '/static/icons/terminal-192.png',
    '/static/icons/terminal-512.png',
    '/static/icons/terminal-maskable-512.png',
    '/static/icons/terminal-apple-touch-icon.png',
];

self.addEventListener('install', (event) => {
    event.waitUntil((async () => {
        const cache = await caches.open(CACHE_VERSION);
        // Individual adds so one failure (e.g. offline at install time) does not
        // abort the whole precache.
        await Promise.all(SHELL_URLS.map(async (url) => {
            try { await cache.add(new Request(url, { cache: 'reload' })); } catch (_) { /* optional */ }
        }));
        await self.skipWaiting();
    })());
});

self.addEventListener('activate', (event) => {
    event.waitUntil((async () => {
        const names = await caches.keys();
        // Keep the offline-download buckets: wiping them on every shell update
        // would silently delete the user's downloaded films and books.
        const keep = new Set([CACHE_VERSION, MEDIA_CACHE, BOOKS_CACHE]);
        await Promise.all(names.filter((n) => !keep.has(n)).map((n) => caches.delete(n)));
        await self.clients.claim();
    })());
});

function isCacheable(request, url) {
    if (request.method !== 'GET') return false;
    if (url.origin !== self.location.origin) return false;
    if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/ws')) return false;
    if (url.searchParams.has('token')) return false;   // media/download links
    if (request.headers.has('range')) return false;    // partial content
    return true;
}

self.addEventListener('fetch', (event) => {
    const request = event.request;
    const url = new URL(request.url);
    if (url.origin === self.location.origin && url.pathname.startsWith(MEDIA_PREFIX)
            && (request.method === 'GET' || request.method === 'HEAD')) {
        event.respondWith(serveMedia(request, url, MEDIA_CACHE, 'video/mp4'));
        return;
    }
    if (url.origin === self.location.origin && url.pathname.startsWith(BOOKS_PREFIX)
            && (request.method === 'GET' || request.method === 'HEAD')) {
        event.respondWith(serveMedia(request, url, BOOKS_CACHE, 'application/octet-stream'));
        return;
    }
    if (!isCacheable(request, url)) return;             // let the browser handle it

    event.respondWith((async () => {
        try {
            const response = await fetch(request);
            // Only store complete, successful, same-origin responses.
            if (response && response.ok && response.type === 'basic') {
                const copy = response.clone();
                event.waitUntil(caches.open(CACHE_VERSION).then((cache) => cache.put(request, copy)).catch(() => {}));
            }
            return response;
        } catch (err) {
            // ignoreVary: the core stamps `Vary: Origin` on every response
            // (CORSMiddleware), but module scripts are fetched in CORS mode —
            // with an `Origin` header — while the precache entries were stored
            // from worker requests without one. Strict Vary matching then misses
            // and offline reloads serve a broken shell (ethos-nas#211: the Books
            // app stayed hidden because books.js never loaded). Same-origin shell
            // assets do not actually vary by Origin, so ignoring it is safe.
            const cached = await caches.match(request, { ignoreSearch: false, ignoreVary: true });
            if (cached) return cached;
            if (request.mode === 'navigate') {
                // Each standalone PWA keeps its own shell when the NAS is
                // unreachable; every other navigation falls back to the desktop.
                const path = url.pathname;
                const fallback = (path === '/notes' || path === '/notes/') ? path
                    : (path === '/videos' || path === '/videos/') ? path
                        : (path === '/music' || path === '/music/') ? path
                            : (path === '/books' || path === '/books/') ? path
                                : (path === '/terminal' || path === '/terminal/') ? path
                                    : '/';
                const shell = await caches.match(fallback, { ignoreSearch: true, ignoreVary: true });
                if (shell) return shell;
            }
            throw err;
        }
    })());
});

// ── Offline media (/__media/<exportId>, /__books/<bookId>[/t<n>]) ──────────
// Written by /static/videos/offline.js and /static/books/offline.js. <video>
// and <audio> ask with `Range`, and a plain 200 makes some browsers refuse to
// seek, so the worker synthesises 206 slices from the cached Blob. A missing
// entry answers 404 (download again).

// Pure RFC 7233 range parser for the offline media cache. Returns
// `{start, end}` (inclusive, clamped to [0, size-1]) or `null` when the
// header is malformed or the range is unsatisfiable (→ HTTP 416).
// Suffix ranges (`bytes=-N`) mean the LAST N bytes, not the first (#496).
function parseByteRange(rangeHeader, size) {
    const match = /bytes=(\d*)-(\d*)/.exec(rangeHeader || '');
    if (!match || (!match[1] && !match[2])) return null;
    let start, end;
    if (match[1]) {
        // bytes=N- or bytes=N-M
        start = parseInt(match[1], 10);
        end = match[2] ? parseInt(match[2], 10) : size - 1;
    } else {
        // bytes=-N → suffix range: last N bytes
        const n = parseInt(match[2], 10);
        start = Math.max(0, size - n);
        end = size - 1;
    }
    if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
    if (end >= size) end = size - 1;
    if (start < 0) start = 0;
    if (start > end || start >= size || size <= 0) return null;
    return { start, end };
}

async function serveMedia(request, url, cacheName, fallbackType) {
    const cache = await caches.open(cacheName);
    const cached = await cache.match(url.pathname);
    if (!cached) return new Response('Not found', { status: 404 });
    const type = (cached.headers.get('content-type') || fallbackType).split(';')[0];
    if (request.method === 'HEAD') {
        const headers = new Headers(cached.headers);
        headers.set('Accept-Ranges', 'bytes');
        return new Response(null, { status: 200, headers });
    }
    const range = request.headers.get('range');
    if (!range) {
        const headers = new Headers(cached.headers);
        headers.set('Accept-Ranges', 'bytes');
        return new Response(cached.body, { status: 200, headers });
    }
    let blob;
    try { blob = await cached.blob(); } catch { return cached; }
    const size = blob.size;
    const parsed = parseByteRange(range, size);
    if (!parsed) {
        return new Response(null, {
            status: 416,
            headers: { 'Content-Range': `bytes */${size}` },
        });
    }
    const { start, end } = parsed;
    const slice = blob.slice(start, end + 1);
    return new Response(slice, {
        status: 206,
        statusText: 'Partial Content',
        headers: {
            'Content-Type': type,
            'Content-Range': `bytes ${start}-${end}/${size}`,
            'Content-Length': String(slice.size),
            'Accept-Ranges': 'bytes',
        },
    });
}

// ── Background Fetch (background downloads for /videos, /books, /music) ──────
// The page registers `backgroundFetch.fetch(tag, [request])` with
// `__ethos_bg_*` query params. Chromium runs the transfer while the app is in
// the background or closed; the success event copies the response into the
// allowlisted target and stores a result marker for the page.

let _bgDbPromise = null;

function bgDb() {
    if (!_bgDbPromise) {
        _bgDbPromise = new Promise((resolve, reject) => {
            const request = indexedDB.open(BG_RESULTS_DB, 1);
            request.onupgradeneeded = () => {
                const db = request.result;
                if (!db.objectStoreNames.contains(BG_RESULTS_STORE)) {
                    db.createObjectStore(BG_RESULTS_STORE, { keyPath: 'tag' });
                }
            };
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error || new Error('Background results store failed'));
        }).catch((error) => { _bgDbPromise = null; throw error; });
    }
    return _bgDbPromise;
}

function bgPutResult(record) {
    return bgDb().then((db) => new Promise((resolve, reject) => {
        const tx = db.transaction(BG_RESULTS_STORE, 'readwrite');
        const store = tx.objectStore(BG_RESULTS_STORE);
        store.put(record);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
        tx.onabort = () => reject(tx.error);
        // Keep the marker table bounded: the app consumes rows, but a wiped
        // PWA could leave markers behind forever.
        const count = store.count();
        count.onsuccess = () => {
            if (count.result <= BG_RESULT_CAP) return;
            const all = store.getAllKeys();
            all.onsuccess = () => {
                const extra = count.result - BG_RESULT_CAP;
                for (const key of all.result.slice(0, extra)) store.delete(key);
            };
        };
    }));
}

function bgIdbWrite(dbName, storeName, value) {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open(dbName);
        request.onupgradeneeded = () => {
            const db = request.result;
            if (!db.objectStoreNames.contains(storeName)) {
                db.createObjectStore(storeName, { keyPath: 'key' });
            }
        };
        request.onsuccess = () => {
            const db = request.result;
            try {
                const tx = db.transaction(storeName, 'readwrite');
                tx.objectStore(storeName).put(value);
                tx.oncomplete = () => resolve();
                tx.onerror = () => reject(tx.error);
                tx.onabort = () => reject(tx.error);
            } catch (error) {
                reject(error);
            }
        };
        request.onerror = () => reject(request.error);
    });
}

function bgKeyAllowed(cacheName, key) {
    if (cacheName === MEDIA_CACHE) return key.startsWith(MEDIA_PREFIX);
    if (cacheName === BOOKS_CACHE) return key.startsWith(BOOKS_PREFIX);
    return false;
}

async function bgStoreResponse(url, response) {
    const cacheName = url.searchParams.get('__ethos_bg_cache') || '';
    const key = url.searchParams.get('__ethos_bg_key') || '';
    const idbName = url.searchParams.get('__ethos_bg_idb') || '';
    const storeName = url.searchParams.get('__ethos_bg_store') || '';
    const type = (response.headers.get('content-type')
        || url.searchParams.get('__ethos_bg_type') || '').split(';')[0];
    const declared = Number(response.headers.get('content-length')) || 0;
    if (cacheName && key && BG_CACHES.has(cacheName) && bgKeyAllowed(cacheName, key)) {
        const cache = await caches.open(cacheName);
        await cache.put(new Request(new URL(key, self.location.origin).href), response);
        return { bytes: declared, type };
    }
    if (idbName && storeName && key && BG_IDB.get(idbName)?.has(storeName)) {
        const blob = await response.blob();
        await bgIdbWrite(idbName, storeName, { key, audio: blob, thumb: null, type: type || 'audio/mpeg' });
        return { bytes: blob.size, type };
    }
    throw new Error('Unknown background download target');
}

function bgAppFromTag(tag) {
    const match = /^ethos-(videos|books|music)-/.exec(String(tag || ''));
    return match ? match[1] : '';
}

self.addEventListener('backgroundfetchsuccess', (event) => {
    event.waitUntil((async () => {
        const tag = event.registration.id;
        let app = bgAppFromTag(tag);
        try {
            const records = await event.registration.matchAll();
            for (const record of records) {
                const url = new URL(record.request.url);
                app = url.searchParams.get('__ethos_bg_app') || app;
                const response = await record.responseReady;
                if (!response || !response.ok) {
                    throw new Error(`HTTP ${response ? response.status : 'no response'}`);
                }
                const stored = await bgStoreResponse(url, response);
                await bgPutResult({
                    tag,
                    app,
                    ok: true,
                    key: url.searchParams.get('__ethos_bg_key') || '',
                    cache: url.searchParams.get('__ethos_bg_cache') || '',
                    db: url.searchParams.get('__ethos_bg_idb') || '',
                    store: url.searchParams.get('__ethos_bg_store') || '',
                    type: stored.type,
                    bytes: stored.bytes,
                    at: Date.now(),
                });
            }
            try { await event.updateUI({ title: 'Downloaded — saved to device' }); } catch { /* older Chrome */ }
        } catch (error) {
            await bgPutResult({
                tag, app, ok: false, error: String(error?.message || error), at: Date.now(),
            }).catch(() => {});
        }
    })());
});

self.addEventListener('backgroundfetchfail', (event) => {
    const tag = event.registration.id;
    event.waitUntil(bgPutResult({
        tag, app: bgAppFromTag(tag), ok: false, error: 'Background download failed', at: Date.now(),
    }).catch(() => {}));
});

self.addEventListener('backgroundfetchabort', (event) => {
    const tag = event.registration.id;
    event.waitUntil(bgPutResult({
        tag, app: bgAppFromTag(tag), ok: false, error: 'Background download aborted', at: Date.now(),
    }).catch(() => {}));
});

self.addEventListener('backgroundfetchclick', (event) => {
    const app = bgAppFromTag(event.registration.id);
    const target = BG_PATHS[app] || '/';
    event.waitUntil((async () => {
        const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        const client = windows.find((entry) => {
            try { return new URL(entry.url).pathname.startsWith(target); } catch { return false; }
        });
        if (client) { await client.focus(); return; }
        if (self.clients.openWindow) await self.clients.openWindow(target);
    })());
});

// ── Web Push (Sticky Notes reminders) ───────────────────────────────────────
// The package service sends `{title, body, tag, url, note_id, …}`. Show one
// notification per reminder tag (a re-fired reminder replaces the old card) and
// send the click to the notes PWA, never to the desktop shell.
// Extended to support multiple PWA apps with app-specific icons and routing.
const PUSH_APP_META = {
    notes: { icon: '/static/icons/notes-192.png', badge: '/static/icons/notes-192.png', defaultUrl: '/notes' },
    videos: { icon: '/static/icons/videos-192.png', badge: '/static/icons/videos-192.png', defaultUrl: '/videos' },
    music: { icon: '/static/icons/music-192.png', badge: '/static/icons/music-192.png', defaultUrl: '/music' },
    books: { icon: '/static/icons/books-192.png', badge: '/static/icons/books-192.png', defaultUrl: '/books' },
    terminal: { icon: '/static/icons/terminal-192.png', badge: '/static/icons/terminal-192.png', defaultUrl: '/terminal' },
    downloads: { icon: '/static/icons/videos-192.png', badge: '/static/icons/videos-192.png', defaultUrl: '/files' },
    backup: { icon: '/static/icons/notes-192.png', badge: '/static/icons/notes-192.png', defaultUrl: '/' },
};
self.addEventListener('push', (event) => {
    let payload = {};
    try {
        payload = event.data ? event.data.json() : {};
    } catch {
        try { payload = { body: event.data ? event.data.text() : '' }; } catch { payload = {}; }
    }
    const app = String(payload.app || 'notes').toLowerCase();
    const meta = PUSH_APP_META[app] || PUSH_APP_META.notes;
    const title = String(payload.title || (app === 'notes' ? 'Sticky Notes' : 'EthOS'));
    const body = String(payload.body || 'Reminder');
    const rawUrl = typeof payload.url === 'string' ? payload.url : meta.defaultUrl;
    const url = rawUrl.startsWith('/') ? rawUrl : meta.defaultUrl;
    const tag = String(payload.tag || `sticky-notes-${app}`);
    event.waitUntil(self.registration.showNotification(title, {
        body,
        tag,
        renotify: true,
        icon: meta.icon,
        badge: meta.badge,
        data: { url, app, noteId: payload.note_id || null },
    }));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const raw = event.notification.data && event.notification.data.url
        ? String(event.notification.data.url)
        : '/notes';
    const app = event.notification.data && event.notification.data.app
        ? String(event.notification.data.app)
        : 'notes';
    const target = new URL(raw.startsWith('/') ? raw : '/notes', self.location.origin).href;
    event.waitUntil((async () => {
        const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        const appClient = windows.find((client) => {
            try {
                const path = new URL(client.url).pathname;
                if (app === 'notes') return path.startsWith('/notes');
                if (app === 'videos') return path.startsWith('/videos');
                if (app === 'music') return path.startsWith('/music');
                if (app === 'books') return path.startsWith('/books');
                if (app === 'terminal') return path.startsWith('/terminal');
                return path.startsWith('/notes');
            } catch { return false; }
        });
        if (appClient) {
            await appClient.focus();
            if ('navigate' in appClient) await appClient.navigate(target).catch(() => {});
            return;
        }
        if (self.clients.openWindow) await self.clients.openWindow(target);
    })());
});
