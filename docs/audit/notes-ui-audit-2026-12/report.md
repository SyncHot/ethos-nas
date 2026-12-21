# Audyt UX/UI — Notes PWA (Core, `/notes`) · 2026-12-21

Ticket: #71 · Powierzchnia: standalone PWA `frontend/notes.html` +
`frontend/static/notes/notes.js` + `frontend/static/css/notes.css` + `frontend/sw.js`.
Endpointy: `/api/auth/login`, proxy pakietu
`/api/packages/ethos-sticky-notes/proxy/api/sticky-notes` (noty, settings, reminders, push key).

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), lokalne HEAD
  (`0e8263e`, drzewo czyste). Token przez realny `POST /api/auth/login` + `localStorage`.
- API pakietu sticky-notes mockowane na warstwie sieci (Playwright `page.route`) — dokładnie ta
  sama technika, co w gardedzy `tests/test_notes_pwa.py`; pakiet nie jest zainstalowany na QA VM, a
  audyt dotyczy frontendu PWA. Fixture: 6 notacji (przypięta żółta notka, niebieska z due-at
  przeterminowanym, zielona checklista 2/3 + reminder, różowa notka, ukończona checklista „Done",
  zarchiwowana pomarańczowa).
- Playwright (Chromium): phone 390×844 (is_mobile, touch, dsf=2); widoki: login / home (seed) /
  empty / search-empty / archive / menu / offline (cache + banner) / package-missing (404) × oba
  motywy (light/dark przez `ethos-theme`) = 16 zrzutów w `shots/` + offline cold start.
- Checki automatyczne: poziomy scroll (`scrollWidth` vs `clientWidth`, 16 widoków), hit-area
  interaktywów (bounding box ≥44 px), kontrast tekstu (WCAG AA 4.5:1 / 3:1 large, computed styles
  na efektywnym — kompozytowanym — tle, 18 próbek), stany: empty/search-empty/archive/menu/
  offline-banner+cache/package-missing, service worker (rejestracja + precache) i offline cold
  start (`setOffline` → reload → shell z cache), `pageerror` + `console.error` przez cały przebieg.
- CSP: stringowe `wait_for_function` zastaje blokadzie `unsafe-eval` — polling przez `page.evaluate`
  (wzorzec `tests/ui_wait.py`, skill `test-vm-portability`).

Wynik automatyczny: **48/54 checków PASS**, 0 `pageerror`, 0 niecelowanych `console.error`
(11 odnotowanych błędów konsoli to symulacje offline/404 — `ERR_INTERNET_DISCONNECTED` i
`missing404` po 2× na motyw). 6 FAIL-ów to jeden finding mierzony per widok × motyw (hit-area:
home, menu, login).

## Findingi

### F1 · Średni · Cele dotykowe <44 px → #269

Pomiar (phone, oba motywy — identyczny w light i dark):

| Kontrola | Pomiar |
|---|---|
| `.notes-modes button` (Note/Task) | 49×21 / 47×21 px |
| `.notes-chips button` (All/Notes/Tasks/Archive) | 39–66×**25 px** |
| `.notes-action` (pin/archive/delete, ~18 na home) | **30×30 px** |
| `.notes-item input[type=checkbox]` | **18×18 px** |
| `.notes-item-add button` (＋) | 32×29 px |
| `#notes-menu-btn` (⋯) | 34×34 px |
| `#notes-search` / `#notes-quick-input` / `#notes-add` | 38 / 43 / 43 px |
| login `.notes-login input` / submit | 38 / 36 px |
| `.notes-menu button/a` | 196×32 px |

Konwencja modułów (WCAG 2.5.5, 44 px) ta sama co w Music (#265) i Videos (#267) — oba findingi
naprawione i zamknięte 2026-12-21. Ticket: **#269** (bug + testing).

## Observations (bez ticketu — decyzje udokumentowane)

- **Kontrast**: 18/18 próbek PASS w obu motywach — w tym kolory kart notek (yellow/pink/blue/
  green/orange, light + dark), badge'e (pinned/due/overdue/done), banner offline, empty-state,
  login (muted + label), chipy nieaktywne. Najniższy zmierzony wskaźnik > progu AA.
- **Formularz logowania działa poprawnie**: submit → `preventDefault`, JSON body, credentials nie
  wyciekają do URL (`notes.js:860`); błąd sieci/pakietu pokazany w `#notes-login-error` z role=alert.
- **Stany ładowania/błędów**: pill „Connecting…" → „Synced" (got), „Package missing" + instrukcja
  instalacji w Package Center przy 404/403 (`loadRemote`, `notes.js:307`), banner offline +
  kolejka outbox (`notes-offline`, cache localStorage), empty-state per filtr (All/Notes/Tasks/
  Archive/search) — wszystkie potwierdzone zrzutami.
- **Offline**: banner + notky z cache renderują się po odcięciu API (07-offline-*); cold start bez
  sieci renderuje shell z precache service workera (09-offline-coldstart, SW active + keys > 0).
- **Poziomy scroll**: brak we wszystkich 16 widokach × motywach.
- **Routing/deep-linki**: brak routingu widoków (stan w pamięci; reload ląduje na liście) — jak w
  Music/Videos, odnotowane tam jako product decision, bez ticketu.
- **Instalacja standalone**: manifest `/manifest-notes.webmanifest`, apple-touch-icon, przycisk
  Install (`#notes-install`, ukryty bez `beforeinstallprompt`), theme-color meta per motyw — obecne.
- **Token w URL**: nie dotyczy — PWA chodzi o proxy API pakietu z nagłówkiem Authorization
  (`apiFetch`), w contra do media/WS. Zgodne z `docs/api-conventions.md`.
- **Escape w search** czyści frazę (`notes.js:905`) — miły detail, działa.

## Artefakty

- `shots/` — 16 zrzutów (8 widoków × 2 motywy) + `09-offline-coldstart.jpg`.
- `results.json` — surowe wyniki checków (name/ok/detail) + zebrane błędy konsoli.
- Skrypt audytowy tymczasowy (nie commitowany — metodologia powyżej odtwarzalna; seed fixture w
  skrypcie, mock sticky-notes API wg `tests/test_notes_pwa.py::route_handler`).