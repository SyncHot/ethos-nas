# Audyt UX/UI — Services (Service Manager) · 2026-12-21

Ticket: #64 · Powierzchnia: `frontend/static/apps/services.js` (+ rdzenie: ui-shell, states,
modal, notification-center, poller, registry) · Endpointy: `/api/containers`, `/api/systemd`,
`/api/ethos-nas-service/{action,status,toggle-enable}`.

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik admin `qa`, lokalne HEAD
  (`faf90d7`, drzewo czyste).
- Playwright (Chromium, 1440×900): login → drawer → okno Services; wszystkie 4 zakładki
  (All / Containers / Systemd / EthOS NAS) × oba motywy (light/dark, przełącznik topbara);
  search + empty-state; maximize/restore/close/reopen; viewport 760 px.
- Zebranie `pageerror` + `console.error` + failed responses przez cały przebieg.
- Audyt stylów: computed styles (panel/table/badges), obecność tokenów `--ui-*`, grep po
  hardcode'owanych kolorach w `services.js`.

Wynik automatyczny: **9/9 checks PASS**, 0 pageerror, jedyne failed request to
`/api/auth/me` 401 przed loginem (oczekiwany bootstrap sesji).

## Findingi

### F1 · Średni · Martwe okno dla non-adminów → #259

`APP_MIN_ROLE` w `frontend/static/core/registry.js` gate'uje `security`, `terminal`,
`processes`, `cron`, `audit` przed non-adminami („avoids a dead window"), ale **nie obejmuje
`services`** — a wszystkie endpointy tej aplikacji są admin-only (`Depends(require_admin)` w
`docker.py`, całe routery `systemd.py` i `ethos_service.py`).

Reprodukcja: login kontem non-admin → drawer/pulpit pokazuje Services → otwarcie daje dwa
callouty błędów („Docker unavailable", „Systemd unavailable") + pustą tabelę.
Fix: jeden wpis `services: 'admin'` w `APP_MIN_ROLE` + test gate'a. Ticket: **#259**.

### F2 · Niski · Karta EthOS NAS pokazuje stale dane → #260

Auto-refresh (`poll` → `_load`) odświeża tylko kontenery i systemd; `_loadEthos()` nie jest
w pollu, a powrót na zakładkę `ethos` refetchuje dane tylko gdy cache jest pusty
(`!state.ethos`). Badge „Running/Stopped", stan portu 9000 i `boot:` mogą pozostać
nieaktualne dowolnie długo (jedyny odświeżacz to ręczny Refresh w karcie).

Reprodukcja: zakładka EthOS → zmień stan serwisu z terminala (`systemctl ...`) lub w Settings
→ poczekaj >30 s / przełącz zakładki i wróć → karta pokazuje stary stan.
Fix: fetch przy wejściu na zakładkę + `_loadEthos` w pollu gdy zakładka aktywna. Ticket: **#260**.

### Obserwacje (bez ticketu)

- **O1** — dwa inline style layoutowe w `services.js` (`justify-content:flex-end`,
  `min-height:180px`): brak hardcode'owanych kolorów, zgodne z resztą aplikacji
  (`packages.js` ma 65), guard `tests/test_app_ui.py` przechodzi. No action.
- **O2** — akcje start/stop/restart nie używają `core/progress.js`: reguła progress obejmuje
  długie akcje (upload/copy/delete/install); akcje serwisów są krótkie i serwowe
  (`container_action` weryfikuje faktyczny start). Akceptowalne.
- **O3** — banner błędu Docker/systemd nie ma inline-retry; globalny Refresh w toolbarze
  pokrywa przypadek, a error-state karty EthOS ma retry (`wireStateActions`). Minor, OK.

## Zweryfikowane poprawnie

| Obszar | Dowód |
|---|---|
| Okna: open/close/maximize/restore/reopen, focus | Playwright 9/9 PASS (`.maximized`, z-order po reopen) |
| Stany ładowania/błędów | skeleton na start, empty-state („No matching services"), callouty błędów per-źródło, status pill |
| Konsola | 0 pageerror; jedyne 401 = pre-login `/api/auth/me` |
| Style | panel radius 15 px, tabela 11 px, tokeny `--ui-*` zdefiniowane i użyte, 0 hex/rgba w `services.js` |
| Breakpoint 760 px | brak poziomego overflow, okno mieści się w viewport |
| EthOS karta | badge Running, port 9000 open, boot tag, wszystkie akcje podpięte (logs/refresh/restart/stop/toggle-enable) |
| Stopki/liczniki | „126 services · 0 containers + 126 units · updated …" zgodne z API |

## Screenshoty

Każdy widok × motyw (light + dark), QA VM:

| Widok | Light | Dark |
|---|---|---|
| All | ![](shots/tab-all-light.jpg) | ![](shots/tab-all-dark.jpg) |
| Containers | ![](shots/tab-docker-light.jpg) | ![](shots/tab-docker-dark.jpg) |
| Systemd | ![](shots/tab-systemd-light.jpg) | ![](shots/tab-systemd-dark.jpg) |
| EthOS NAS | ![](shots/tab-ethos-light.jpg) | ![](shots/tab-ethos-dark.jpg) |

Dodatkowo: [search empty-state](shots/search-empty-state.jpg),
[maximized](shots/maximized.jpg), [narrow 760 px](shots/narrow-760.jpg).

## Podsumowanie

Aplikacja jest zgodna z systemem okien EthOS (shell, tokeny, metryki, oba motywy) i nie ma
cichych failów w konsoli. Dwa realne problemy — obie poprawki wystawione jako osobne tickety:
**#259** (gate widoczności dla non-adminów, średni) i **#260** (świeżość danych karty EthOS,
niski). Trzy obserwacje uznano za akceptowalne (patrz sekcja "Obserwacje").
