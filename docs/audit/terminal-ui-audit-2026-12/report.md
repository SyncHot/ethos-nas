# Audyt UX/UI — Terminal (Core, desktop app + PWA `/terminal`) · 2026-12-21

Ticket: #70 · Powierzchnie: desktop app `frontend/static/apps/terminal.js`
(`renderTerminalPage`, okno window-manager) oraz standalone PWA `frontend/terminal.html` +
`frontend/static/terminal/{terminal,suggest,completion}.js` + `frontend/static/css/terminal.css`.
Endpointy: `/api/terminal/{options,complete,history,paste-image}`, WS `/ws/terminal/{target}`,
`/api/containers` (lista kontenerów w pickerze).

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), build
  v2.57.45 — od v2.57.45 do HEAD (`301f6c9`) nie zmianiono żadnego pliku Terminala
  (`git diff --name-only v2.57.45..HEAD` → tylko `notes.css` + docs), więc UI na VM
  odpowiada kodowi HEAD. Token przez realny login w UI (`#loginOverlay` / formularz PWA).
- Playwright (Chromium): desktop 1440×900; PWA phone 390×844 (is_mobile, touch, dsf=2).
  Widoki × motywy (light/dark przez `ethos-theme` / klasa `<html>`): desktop connected,
  picker targetów, dwa taby, shell-exited, PWA main/menu/tabs × 2 motywy + phone menu/main
  = 14 zrzutów w `shots/`.
- Checki automatyczne (2 skrypty, `results.json` + `results2.json`): otwarcie okna xterm,
  status WS do `connected`, round-trip PTY (`echo` → output w `.xterm-rows`), picker
  (otwarcie + Escape), Alt+N drugi tab, close taba, `exit` → status „shell exited…",
  window-manager (maximize zmienia rozmiar, close usuwa okno + close-guard zwalnia PTY),
  PWA: login gate → main, pane xterm, pill `is-ok`, menu, `+` nowy tab, poziomy scroll
  (phone), hit-area interaktywów ≥44 px (phone), `pageerror` + `console.error` przez cały przebieg.
- CSP: polling przez `page.evaluate` (wzorzec `tests/ui_wait.py`, bez `unsafe-eval`).

Wynik automatyczny: **32/34 checków PASS**, 0 `pageerror`. 2 FAIL-e to jeden finding
(hit-area PWA, mierzony osobno dla kontrolek głównych i menu) — ticket **#270**.
Jedyne `console.error` to oczekiwany 401 `/api/auth/me` przed zalogowaniem (sonda sesji
→ login overlay) — nieciche, proceduralnie poprawne.

## Findingi

### F1 · Średni · Cele dotykowe PWA <44 px → #270

Pomiar phone 390×844 (identyczny w light i dark):

| Kontrola | Pomiar |
|---|---|
| `.term-tab-close` (× na tabie) | **15×13 px** |
| `#term-tab-add` (+) | 30×30 px |
| `#term-menu-btn` (⋯) / `.term-icon-btn` | 34×34 px |
| menu: install / notifications / paste image / theme / desktop link / logout | 252×**32 px** |
| `#term-alerts` (select) | 113×**28 px** |

Konwencja 44 px (WCAG 2.5.5) ta sama co w Music (#265), Videos (#267), Notes (#269) —
wszystkie naprawione. Ticket: **#270** (bug + testing). Desktop app window celowo poza
Zakresem #270 (mysz, nie dotyk).

## Observations (bez ticketu — decyzje udokumentowane)

- **Przepływy end-to-end**: login → desktop → `openApp('terminal')` → WS `connected` →
  round-trip PTY działa na obu powierzchniach w obu motywach. `exit` w shellu daje czytelny
  status „shell exited — pick a target to reconnect" (desktop) / „shell exited" (PWA pill).
- **Stany ładowania/błędów**: xterm mount failure → czytelna karta z instrukcją reload;
  kody WS 4001/4002/4003/4004 mapowane na osobne komunikaty (`terminal.js` onClose);
  reconnect z jittered backoff przez `core/ws.js`; docker niedostępny → nota w pickerze;
  brak userów/agentów → opisane stany puste w pickerze. Brak cichych failów (0 pageerror,
  console czysty poza oczekiwanym pre-login 401).
- **Obsługa okien**: open/close/resize/maximize przez window-manager działają;
  `registerCloseGuard('terminal', …)` zwalnia wszystkie PTY przy zamknięciu okna
  (bez tego każdy otwarty tab wyciekałby WS + proces shellu do reloadu strony); focus z-order
  standardowo (`focused` klasa, resize handles).
- **Multi-tab**: Alt+N / Alt+W (gdy xterm ma focus), przycisk `+`, close per tab;
  każdy tab = niezależna sesja PTY ze swoim sid (`et-<sid>` tmux) — reload strony
  re-attachuje tę samą sesję (sessionStorage sid).
- **Spójność stylów**: `terminal.css` używa wyłącznie tokenów `var(--*)` (73 wystąpienia);
  jedyny wyjątek to border-y status pilli (`rgba(21,128,61,.35)` itd.) — dekoracyjne,
  niskie severity, bez ticketu (wzorzec z audytów Music/Videos/Notes). Desktop app
  buduje toolbar inline'owymi stylami na tokenach (#81) — zgodne z `docs/app-ui.md`
  (Terminal nie jest na liście wyjątków layoutu, ale nie łamie metryk shella: brak
  własnego raila, paddingi standardowe).
- **Uprawnienia**: Terminal jest admin-only (`APP_MIN_ROLE.terminal = 'admin'` w registry,
  `_admin_only` na wszystkich endpointach, karta „Admin access required" w PWA) —
  pokryte guardami `tests/test_terminal_pwa.py` / `tests/test_terminal.py`; nie tworzyłem
  konta non-admin na QA VM (inwazyjne), audyt oparty na kodzie + istniejących testach.
- **Escape/hit-area desktop**: picker zamyka się Escape'em (modal contract), focus trap
  z `core/modal.js`; opcje budowane DOM API (textContent) — brak innerHTML na danych
  z systemu (username/container names).
- **Horizontal scroll**: brak na phone (main + menu).
- **Paste image / OSC 52**: ścieżki pokryte istniejącymi testami E2E
  (`test_terminal_image_paste*.py`, OSC 52 w `test_terminal_pwa.py`) — nie powtarzałem
  ich w audycie (nie UX/UI).

## Artefakty

- `shots/` — 14 zrzutów: desktop (connected light/dark, picker, dwa taby, shell-exited),
  PWA desktop-size (main/menu/tabs × light/dark), PWA phone (menu, main).
- `results.json`, `results2.json` — surowe wyniki checków (name/ok/detail) + błędy konsoli.
- Skrypty audytowe tymczasowe (`/tmp/term-audit/audit*.py`, nie commitowane — metodologia
  powyżej odtwarzalna; login przez realny formularz, bez mocków).