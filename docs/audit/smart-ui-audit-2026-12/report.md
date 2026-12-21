# Audyt UX/UI — SMART (Core, desktop app) · 2026-12-21

Ticket: #68 · Powierzchnia: desktop app `frontend/static/apps/smart.js` (okno window-manager,
single-pane shell `mountShell`: panel RAID + karty dysków + inline detal z tabelą atrybutów,
wykresem temperatury 24 h i self-testami).
Endpointy: `GET /api/smart`, `/api/smart/raid`, `/api/smart/history`, `/api/smart/{device}`,
`/api/smart/{device}/selftest-log` (otwarte GET-em), `POST /api/smart/{device}/self-test`
(`require_admin`), `/api/health/status` (trendy).

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), build
  v2.57.48 — od v2.57.48 do HEAD (`8d2576d`, v2.57.49+2) nie zmieniono żadnego pliku
  powierzchni SMART ani shella (`git diff --name-only v2.57.48..HEAD` → tylko `storage.js`
  + artefakty wydania), więc UI na VM odpowiada kodowi HEAD dla tej powierzchni.
  Token przez realny login w UI (`#loginOverlay`).
- Playwright (Chromium): desktop 1440×900. Zrzuty w `shots/`: main × light/dark,
  detal × light/dark (na VM variants error — patrz niżej), karta błędu po zainjektowanym
  500, widok zmaksymalizowany = 6 zrzutów.
- Checki automatyczne (`results.json`, skrypt w historii sesji #68): login → desktop,
  `openApp('smart')` → window mounted, skeleton → content (listy dysków i RAID), karty
  dysków + licznik, detal (skeleton → karta błędu z Retry na VM), close detalu, refresh,
  **zainjektowany 500 `/api/smart` → karta błędu z Retry → retry odzyskuje listę**,
  window-manager (maximize zmienia rozmiar, minimize, restore z taskbara, close usuwa okno),
  pageerror + console.error przez cały przebieg, statyczny audyt hardcode'owanych kolorów
  w `smart.js`.
- Stan VM: 2 wirtualne dyski (`zram0`, `vda`), `smartctl --json` na nich zawodzi →
  lista pokazuje karty z notatką „Basic health only", a `GET /api/smart/{device}` zwraca
  503 — detal na VM kończy się kartą błędu z Retry (to jedyna dostępna wariant detalu na
  VM; ścieżka happy-path tabeli atrybutów zweryfikowana z kodu, production hw ma prawdziwe
  dyski z SMART). RAID: empty-state (brak mdadm/array na VM).

Wynik: **16/17 checków PASS** (jeden „FAIL" to artefakt skryptu: regex kolorów finds `#143`
w komentarzu `issue #143` — to odwołanie do ticketa, nie kolor), **0 `pageerror`**.
`console.error`: tylko oczekiwane — 401 `/api/auth/me` przed logiem, 503 detalu wirtualnego
dysku i 500 z celowo zainjektowanego testu error-state.

## Findingi

### F1 · Średni · Role-aware UI: self-test buttons widoczne dla non-admin → #273

`smart.js` nie ma żadnego checku roli (`isAdmin()`), a backend egzekwuje role asymetrycznie:
`POST /api/smart/{device}/self-test` ma `Depends(require_admin)` (`backend/routers/smart.py:247`),
wszystkie GET-y są otwarte. `smart` nie jest w `APP_MIN_ROLE` (`core/registry.js:49`) — apka
widzi każdy zalogowany user (zgodnie z decyzją z audytu #69: apka zostaje open, gate'owane są
akcje admin-only w UI). Dla non-admina panel szczegółów pokazuje przyciski **Short test /
Long test / Abort**, których klik kończy się toastem z surowym 403. Ten sam wzorzec co
Storage (#271). Zweryfikowane z kodu; live na koncie non-admin nie testowano (inwazyjne
tworzenie konta na QA VM — jak w #69). Ticket: **#273** (bug + testing).

### F2 · Niski · Panel RAID znika cicho przy błędzie fetchu → #274

`loadRaid()` w catch-u wykonuje `host.innerHTML = ''` + `logError` — sekcja RAID znika bez
karty błędu i bez retry, w kontraście do `loadDisks()`, które renderuje `errorState` +
retry + status pill `error`. Endpoint `/api/smart/raid` jest projektowany jako never-fail
(graceful empty result), więc ścieżka jest trudna do osiągnięcia — ale gdy do niej dojdzie,
UI łamie regułę „brak cichych faili". Ticket: **#274** (bug + testing).

## Observations (bez ticketu — decyzje udokumentowane)

- **Przepływy end-to-end**: login → desktop → `openApp('smart')` → RAID + listy dysków
  ładują się skeleton→content ze statusem; refresh przerysowuje; detal otwiera/zamyka się
  toggle'em; poll co 60 s cicho odświeża (zatrzymuje się przy zamknięciu okna przez
  `shell.root.isConnected` guardy). Empty-state RAID zweryfikowany live; empty-state dysków
  z kodu (ta sama funkcja `emptyState` co RAID — na VM są 2 dyski).
- **Stany ładowania/błędów**: skeleton (`ethos-skeleton`) na starcie i przy refresh; karta
  błędu z Retry zweryfikowana live dwoma drogami (naturalny 503 detalu wirtualnego dysku +
  zainjektowane 500 listy z odzyskiem); `console`/`pageerror` czyste poza oczekiwanym.
- **Obsługa okien**: maximize/minimize/restore-z-taskbara/close wszystkie PASS; brak długich
  akcji w apce poza `POST self-test` (smartctl zwraca się natychmiast, test leci po stronie
  dysku) za `showConfirm` — progress.js nie jest tu wymagany.
- **Style**: pełne `mountShell` + `.ui-*` (rail false — single-pane, zgodnie z projektem);
  0 hardcode'owanych kolorów w `smart.js` (wyłącznie tokeny; canvas temperatury czyta
  `--ui-accent`/`--ui-border`/`--text-3` z `getComputedStyle`, więc motyw light/dark
  respektuje); escaping przez `escapeHtml`/`escapeAttr` everywhere; light+dark screenshoty.
- **Detal 503 na dyskach bez SMART** (wirtualne `zram0`/`vda`): lista pokazuje przyjazną
  notatkę („Basic health only"), a detal surową kartę błędu z Retry, który nigdy nie odzyska.
  Decyzja: **bez ticketu** — na production hw dyski mają SMART albo nie ma ich w listach
  fizycznych; karta błędu zawiera wyjaśnienie („root privileges may be required"). Jeśli
  problem zaistnieje na prodzie → promować do feature (render notatki z listy zamiast 503).
- **Self-test bez busy-state**: przyciski nie są disabled w trakcie POST-u; smartctl `-t`
  zwraca się w <1 s (test kontynuuje się po stronie dysku), a confirm modal już istnieje —
  accepted, bez ticketu.

## Artefakty

- `shots/main-{light,dark}.jpg` — widok główny (RAID empty + 2 karty dysków), oba motywy
- `shots/detail-error-{light,dark}.jpg` — detal na VM (503 wirtualnych dysków → karta błędu z Retry)
- `shots/error-state-light.jpg` — karta błędu listy po zainjektowanym 500 + Retry
- `shots/main-maximized-light.jpg` — window-manager maximize
- `results.json` — 17 checków (16 PASS + 1 artefakt skryptu), console/pageerror logi