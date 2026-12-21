# Audyt UX/UI — Music PWA (Core, `/music`) · 2026-12-21

Ticket: #73 · Powierzchnia: standalone PWA `frontend/music.html` + `frontend/static/music/`
(23 moduły) + `frontend/static/css/music.css` + `frontend/sw.js`.
Endpointy: `/api/auth/{login,logout}`, `/api/music/*`.

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), lokalne HEAD
  (`e41714e`, drzewo czyste).
- Playwright (Chromium): phone 390×844 (is_mobile, touch, dsf=2) i tablet 1024×768; wszystkie
  7 widoków (home / search / podcasts / radio / library / downloads / settings) × oba motywy
  (light/dark przez `ethos.music.theme`) = 27 zrzutów w `shots/` + cold start offline.
- Checki automatyczne: poziomy scroll (`scrollWidth` vs `clientWidth`), `pageerror` +
  `console.error` + failed responses (≥400) przez cały przebieg, hit-area interaktywów
  (bounding box ≥44 px), kontrast tekstu (WCAG AA 4.5:1 / 3:1 large, computed styles na
  effective background), spójność font-family, obecność empty/skeleton/error states.
- Logowanie: **uwaga** — formularz logowania jest zepsuty (finding F1), więc audyt logował się
  tokenem przez `/api/auth/login` + `localStorage` (dokładnie jak `tests/test_music_pwa.py`).

Wynik automatyczny: **27/29 checków PASS**, 0 `pageerror`, 0 `console.error`, 0 failed requests.
Dwa „FAIL-e" (`phone/downloads/nav-visible`) są projektowe: na telefonie „Pobrane" nie jest w
bottom barze (`mu-navitem-tablet`, `display:none` <900 px) — wchodzi się przez menu (⋮ →
Downloads). Na tablecie nav jest widoczny i przechodzi.

## Findingi

### F1 · Wysoki · Formularz logowania bez handlera submit — credentials wyciekają do URL → #263

`wirePublicUi()` (jedyny bind `submit → login`, `frontend/static/music/wire.js:278`) wywoływana
tylko z `startApp()` (`state.js:350`), a `startApp()` startuje **po** zalogowaniu. Przy pierwszym
wejściu (brak tokenu) `music.js` woła `showLogin()` bez wiringu:

1. Klik „Sign in" = natywna wysyłka GET → hasło w URL (`/music?username=qa&password=<pw>`),
   browser history i logi dostępu.
2. Login nigdy się nie kończy — na telefonie (główna powierzchnia PWA) zalogowanie się nie da.

Reprodukcja: `/music` bez tokenu → fill `#mu-username`/`#mu-password` → klik `#mu-login-submit`
→ URL zawiera query z hasłem, formularz nadal widoczny. Potwierdzone 2026-12-21 na `e41714e`.
Testy tego nie łapały, bo wstrzykują token do `localStorage`. Obecne od splitu modułów (`1f4c616`).
Ticket: **#263** (bug + testing).

### F2 · Średni · Cele dotykowe <44 px → #265

`music.css` deklaruje „44 px minimum hit area (WCAG 2.5.5)", respektują go tylko `.mu-icon-btn`
i `.mu-row-more`. Pomiar (phone, oba motywy): `.mu-chip` **36 px** (filtry search/podcasts/radio/
library — 45 elementów łącznie), `.mu-tab` **40 px**, `select.mu-select` / `button.mu-btn.small`
**29–31 px**, checkboxy Settings **20×20 px**. Ticket: **#265** (bug + testing).

### F3 · Niski · Kontrast kafelków Home < AA → #264

`tile-library`: biały na `rgb(83,126,236)` = **3.77:1** (< 4.5 dla 14.5 px); `tile-radio`:
biały na `rgb(20,138,8)` = 4.5:1 (granica). Kolory hardcode'owane, identyczne w obu motywach.
Ticket: **#264** (bug + testing).

## Observations (bez ticketu — decyzja udokumentowana)

- **Brak deep-linków/routingu widoków**: `ui.view` jest stanem w pamięci; `history.pushState`
  tylko dla detalu playlisty (`playback.js:68,82`) z obsługą `popstate`. Reload zawsze ląduje na
  home. Dla PWA entry-pointowego to akceptowalne; nie tworzono ticketu (product decision).
- **Downloads na telefonie** tylko przez menu (⋮) — projektowe (`mu-navitem-tablet`), zgodne z
  `docs/music-ux.md` (6-tab bottom bar + menu); nie finding.
- **Empty/skeleton/error states**: obecne i renderują się (search empty-state potwierdzony w
  obu motywach; `.mu-skeleton`/`.mu-error` w CSS + kodzie widoków).
- **Offline cold start**: PASS — po precache service workera strona `#mu-app` renderuje się z
  wyłączoną siecią (`shots/offline-coldstart.jpg`), zgodnie z network-first `sw.js`.
- **Fonty**: spójne (`-apple-system/Segoe UI/Roboto`) we wszystkich widokach × motywach.
- **Poziomy scroll**: brak we wszystkich 14 kombinacji widok×motyw (phone i tablet).

## Artefakty

- `shots/` — 27 zrzutów (widok × motyw × phone/tablet) + `offline-coldstart.jpg`.
- Checki: hit-area / kontrast / fonty / empty-states mierzone computed styles (Playwright,
  QA VM); skrypt audytowy tymczasowy (nie commitowany — metodologia powyżej odtwarzalna).
