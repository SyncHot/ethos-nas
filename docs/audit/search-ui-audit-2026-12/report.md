# Audyt UX/UI — Search / Universal Search (Core, desktop app) · 2026-12-21

Ticket: #63 · Powierzchnia: desktop app `frontend/static/apps/search.js` (okno window-manager,
single-pane shell `mountShell(rail:false)`: input z debounce 500 ms, chipy typu, sort, min size,
scope select z `/api/files/search-roots`, grupowane wyniki per root, recents w localStorage).
Endpointy: `GET /api/files/search-roots`, `GET /api/files/universal-search`
(`backend/routers/files_search.py`, delegacja do `services/search_service.py`), pobieranie przez
`GET /api/files/download?token=` (konwencja repo dla media).

## Metodologia
- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), build HEAD
  v2.57.57 — tree czysty, brak zmian powierzchni Search od ostatniego release.
  Token przez realny login w UI (`#loginOverlay`).
- Playwright (Chromium, Python sync API): desktop 1440×900. Zrzuty w `shots/`: main × light/dark,
  wyniki × light/dark, empty-state, karta błędu po zainjektowanym 500, widok zmaksymalizowany —
  7 zrzutów.
- Checki automatyczne (`results.json`, skrypt `/tmp/search-audit-63.py` w historii sesji #63):
  login → desktop, `openApp('search')` → shell zamontowany, scope select zapełniony z
  search-roots (3 opcje), initial empty-state, happy-path search (`q=a` → 186 wyników, status
  pill, recents chip), chip typu (aktywacja + re-search), empty-state dla no-match,
  **zainjektowany 500 `/api/files/universal-search` → karta błędu → klik Retry** (pattern
  `route.fulfill`), unroute, window-manager (maximize 1100×750 → 1440×900, close usuwa okno),
  reopen (stan modułu: input + wyniki spójne), console/pageerror przez cały przebieg, statyczny
  audyt hardcode'owanych kolorów w `search.js` (grep `#hex`/`rgb(`/`hsl(` → 0 trafień).
- Stan VM: jeden realny root `/home/qa` (non-admin view) — search zwraca wyniki i statystyki
  per-root poprawnie.

Wynik: **16/18 checków PASS**, **0 `pageerror`**. Dwa FAIL: (1) Retry na karcie błędu nie
odzyskuje — to realny finding F1 (potwierdzony live); (2) „console: no unexpected errors" —
jedyny console error to surowy `Failed to load resource: 500` z **celowo zainjektowanego**
testu error-state (oczekiwany szum, tak jak w audycie #68).

## Findingi
### F1 · Średni · Karta błędu search ma przycisk Retry, który nic nie robi → ticket fix
`doSearch()` w catch-wy renderuje `errorState({detail})` (`frontend/static/apps/search.js:203`),
a `core/states.js:78` dołącza przycisk `data-state-action="retry"` — ale `search.js` **nigdy nie
importuje ani nie woła `wireStateActions`**, więc klik Retry jest martwy. Zweryfikowane live na
QA VM: po zainjektowanym 500 i od-route'owaniu trasy klik w Retry pozostawia kartę błędu
(check „error-state: Retry re-runs the search" FAIL). Każda inna apka z `errorState`
(`smart.js:86,159,230`, `storage.js`, `services.js`, `sharing.js` itd.) wiąże retry przez
`wireStateActions(host, {retry: …})`. Łamie AC audytu „karta błędu z retry" i regułę
„brak cichych faili". Ticket: **#281** (bug + testing).

### F2 · Niski · Wyścig równoległych wyszukiwań + brak busy-state przycisku Search → ticket fix
`doSearch()` nie ma sekwencjonowania żądań: debounce 500 ms łagodzi pisanie, ale zmiana scope /
chipu typu / sort podczas trwającego zapytania startuje kolejne `apiRequest`, a wynik rysuje się
„last-arrival-wins" (`search.js:196-207`) — starsza odpowiedź może nadpisać nowszą (np. wyniki
ze starego scope'u przy nowym statusie). Dodatkowo przycisk `#usGoBtn` nie jest disabled w
trakcie zapytania (double-submit tworzy równoległe fetch'e tego samego zapytania). Minimum:
token żądania / `AbortController` + disabled during flight. Ticket: **#282** (bug + testing).

## Observations (bez ticketu — decyzje udokumentowane)
- **Przepływy end-to-end**: login → desktop → `openApp('search')` → roots ładują się z
  search-roots, search happy-path (186 wyników w 0.0 s), recents chip + klik, chip typu
  re-searchuje, sort prze-renderowuje bez nowego żądania, empty-state no-match, reopen zachowuje
  stan modułu spójnie (input + wyniki). All-volume scope dla non-admina pomijany server-side
  (`search-roots` zwraca tylko uprawnione rooty) — UI nie ma admin-only akcji, brak role-aware
  UI do zrobienia (wcontra patternu #273/#271).
- **Stany ładowania/błędów**: „Searching all volumes…" + status pill `Searching…` w locie;
  karta błędu z Retry jest, ale martwa → F1. `loadRoots` w catch tylko loguje (scope zostaje
  „All volumes") — celowe, udokumentowane w kodzie („Non-fatal: automatic scopes still work
  server-side"), a backend i tak raportuje `skipped_roots` w wynikach (callout w UI). Accepted.
- **Obsługa okien**: maximize/restore/close PASS; single-pane bez railu — zgodnie z projektem
  (`rail:false`); długich akcji poza search nie ma, progress.js niewymagany.
- **Style**: pełne `mountShell` + `.ui-*` (`.ui-result-row`, `.ui-result-icon`, `.ui-list`
  zdefiniowane w `ethos-ui.css:523-532`); 0 hardcode'owanych kolorów; escaping
  `escapeHtml`/`escapeAttr` wszędzie; inline style'y to wyłącznie layout (`flex:1`, `width:80px`)
  — guard `tests/test_app_ui.py` zielony, accepted. Light+dark screenshoty.
- **Token w `?token=`** przy download — udokumentowana konwencja repo dla media/WebSocket
  (`AGENTS.md`: „also cookie, ?token= for media"), nie finding.
- **Chipy typu bez `aria-pressed`** — stan podany tylko wizualnie (`.primary`); w repo wzorzec
  chipów z `aria-pressed` nie jest ugruntowany (tylko `settings.js`). Kosmetyka a11y bez wpływu
  funkcjonalnego — bez ticketu; można wpleść przy okazji F2 jeśli autor uzna.
- **Klik wiersza pliku otwiera folder nadrzędny** (nie preview pliku) + osobisty przycisk
  download — projektowo spójne z „search → open in Files"; bez ticketu.

## Artefakty
- `shots/main-{light,dark}.jpg` — widok początkowy (input + chipy + empty hint), oba motywy
- `shots/results-{light,dark}.jpg` — wyniki wyszukiwania (grupy per root, tagi rozmiaru, daty)
- `shots/empty-light.jpg` — empty-state „No files matching"
- `shots/error-state-light.jpg` — karta błędu po zainjektowanym 500 (+ martwy Retry → F1)
- `shots/main-maximized-light.jpg` — window-manager maximize
- `results.json` — 18 checków (16 PASS + F1 + oczekiwany console szum testu), logi console/pageerror
