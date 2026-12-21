# Audyt UX/UI — Videos PWA (Core, `/videos`) · 2026-12-21

Ticket: #72 · Powierzchnia: standalone PWA `frontend/videos.html` +
`frontend/static/videos/{videos,offline}.js` + `frontend/static/css/videos.css` + `frontend/sw.js`.
Endpointy: `/api/auth/login`, `/api/files/raw`, `/api/videos/{bootstrap,config,download-settings,exports,hls,info,library,stream,transcode,resume,list,thumbnail,subtitles}`.

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), lokalne HEAD
  (`eefd14c`, drzewo czyste). Fixture: 3 media ffmpeg (2 odcinki serialu + film + .srt) w
  `/tmp/vd-audit-media` na VM, roots ustawione przez `POST /api/videos/config` (bootstrap total=3).
- Playwright (Chromium): phone 390×844 (is_mobile, touch, dsf=2); widoki: login / home (półki) /
  movies grid / series / show detail (inline) / movie sheet / search empty / player / downloads /
  settings × oba motywy (light/dark przez `ethos-theme`) = 21 zrzutów w `shots/` + offline cold start.
- Checki automatyczne: poziomy scroll (`scrollWidth` vs `clientWidth`), `pageerror` +
  `console.error` + failed responses (≥400) przez cały przebieg, hit-area interaktywów
  (bounding box ≥44 px), kontrast tekstu (WCAG AA 4.5:1 / 3:1 large, computed styles na
  effective background), empty-state, realny submit formularza logowania, offline cold start
  (precache SW → `setOffline` → reload).
- Logowanie: token przez `/api/auth/login` + `localStorage` (jak `tests/test_videos_pwa_ui.py`);
  dodatkowo osobny przebieg realnym formularzem (bez wstrzykiwania tokenu).

Wynik automatyczny: **22/27 checków PASS**, 0 `pageerror`, 0 `console.error`, 0 failed requests.
5 FAIL-ów to dwa findingi mierzone per motyw (hit-area ×2, kontrast light ×1) + login hit-area
×2 (to samo co F1 na ekranie logowania).

## Findingi

### F1 · Średni · Cele dotykowe <44 px → #267

Pomiar (phone, oba motywy, home/library/login): `.vd-tab` **30 px** (4 zakładki),
`.vd-tabs .vd-select` (sort/genre) **36 px**, `#vd-downloads-btn` / `#vd-menu-btn`
(`.vd-icon-btn`) **40×40 px**, `#vd-search` **42 px**, `.vd-btn` / `#vd-login-submit` **42 px**.
Moduł nie deklaruje inaczej niż convention WCAG 2.5.5 (44 px); analogiczny finding w Music
→ #265. Ticket: **#267** (bug + testing).

### F2 · Średni · `.vd-select` nieczytelny w motywie light → #266

`frontend/static/css/videos.css:522` — `.vd-select { background: rgba(255,255,255,0.14);
color: #fff; }` to stylizacja pod ciemną nakładkę playera, ale reguła dotyka też selectów
sort/genre w zakładkach biblioteki (`.vd-tabs .vd-select`), które w motywie light stoją na
jasnym panelu: kontrast **1.12:1** (AA wymaga 4.5:1 dla 11 px) — etykiety praktycznie
niewidoczne. Dark przechodzi (bialy na ciemnym). Ticket: **#266** (bug + testing).

## Observations (bez ticketu — decyzje udokumentowane)

- **Formularz logowania działa poprawnie**: submit → `login()` z `preventDefault`, credentials
  nie wyciekają do URL (check PASS; w contra do audytu Music F1/#263 — Videos podpiął wiring
  przed `showLogin()`, `videos.js:2128`).
- **Offline cold start**: PASS — po precache service workera strona renderuje shell z wyłączoną
  siecią (`shots/09-offline-coldstart.jpg`), network-first `sw.js`, API za JWT.
- **Poziomy scroll**: brak we wszystkich widokach × motywach (10 kombinacji + login).
- **Empty/stany ładowania**: `renderLoading()` („Reading your library…"), `.vd-empty`
  („Nothing here yet" / „No matches" — search empty potwierdzony w obu motywach), karta błędu
  playera z retry (`#vd-player-error` + „Try again") obecne w kodzie i CSS.
- **Player**: media ładują się i grają w obu motywach (duration >1 s, check PASS); overlay
  playera jest ciemny projektowo w obu motywach (zrzuty 06-* identyczne — to expected).
- **Routing/deep-linki**: brak routingu widoków (stan w pamięci; reload ląduje na home) — jak
  w Music (odnotowane tam jako product decision, bez ticketu); tu analogicznie.
- **Instalacja standalone**: manifest `/manifest-videos.webmanifest`, ikony, apple-touch-icon,
  przycisk Install (`#vd-install`) — obecne; theme-color meta per motyw.
- **Tokeny w URL**: `withToken()` dokleja `?token=` do `/api/videos/stream|transcode|thumbnail`
  i `/api/files/raw` — zgodne z konwencją repo (media + WS nie mają nagłówków; `docs/api-conventions.md`),
  nie finding.

## Artefakty

- `shots/` — 21 zrzutów (widok × motyw) + `09-offline-coldstart.jpg`.
- `results.json` — surowe wyniki checków (name/ok/detail) + zebrane błędy konsoli/requestów.
- Skrypt audytowy tymczasowy (nie commitowany — metodologia powyżej odtwarzalna; fixture ffmpeg
  generowany jak w `tests/test_videos_pwa_ui.py::make_media`).