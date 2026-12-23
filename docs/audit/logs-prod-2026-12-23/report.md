# Audyt logów produkcji ethos-nas — 2026-12-23

Ticket: #362 · Zakres: `journalctl -u ethos-nas` + analiza wzorców · Host: qwen4 (192.168.50.119),
produkcja `ethos-nas.service` na :9000.

## Metoda i okno czasowe

- Źródło: `journalctl -u ethos-nas --since "7 days ago"` → **9745 linii**.
- **Uwaga o retencji:** journal sięga tylko do **Dec 19 10:34** (~4 dni, nie 7) — rotacja/vacuum
  journald. Wszystkie liczby poniżej dotyczą okna Dec 19 10:34 → Dec 23 10:12.
- Klasyfikacja: tracebacks/5xx, kody odpowiedzi, 401/404 wg ścieżki, WARNING wg wzorca,
  cykl życia usługi (systemd), logi PAM.
- `/api/logs` (admin) pominięty — wymagałby poświadczeń produkcyjnych; `events.jsonl` produkcji leży
  w DATA_DIR poza drzewem repo (nieczytelny bez sudo), a INFO+ i tak trafia do stdout/systemd journal,
  więc journal jest pełnym pokrywającym źródłem dla tej analizy.

## Podsumowanie liczbowe

| Kategoria | Liczba | Uwagi |
|---|---|---|
| Odpowiedzi HTTP | 200: 1671 · 304: 2651 · 401: 123 · 404: 70 · **500: 2** | brak 502/503 |
| Tracebacki ASGI | 3 (jedno zdarzenie) | patrz F1 |
| WARNING `pressure_guard` | **401** | dominujący szum, patrz F3 |
| Restarty usługi | 6 startów / 4 dni | zgodne z wydawnictwami v2.58.x |
| Hałas PAM przy logowaniu | 46 (32 + 14) | host-level, nieszkodliwy |

## Findings

### F1 — współbieżna operacja na pakiecie zwraca 500 zamiast 409 (traceback w logach) · P1 · bug

- **Wystąpienia:** 1 zdarzenie, 3 tracebacki (jeden request).
- **Przykład:** `Dec 22 09:01:24` — `POST /api/packages/vmm/update` → `500 Internal Server Error`,
  w journal pełny Exception Group Traceback kończący się
  `backend.services.package_schema.PackageError: Another operation is already running for vmm`.
- **Przyczyna (zweryfikowana w kodzie):** `package_jobs.create()`
  (`backend/services/package_jobs.py:63`) rzuca `PackageError(..., 409)` (oraz `503` przy memory
  pressure), ale `_start_job()` w `backend/routers/packages.py:526` woła `package_jobs.create()`
  **poza** blokiem `except PackageError` — wyjątek ucieka do ASGI → 500 + traceback zamiast
  czystego 409/503. Dotyczy wszystkich endpointów przez `_start_job`: install, update, uninstall,
  bulk-delete.
- **Skutek:** klient nie dostaje sensownego statusu (409 "już trwa" / 503 "mało pamięci"), logi
  production śmieją się tracebackami; realny stan (race dwóch operacji) jest maskowany.
- **Follow-up:** ticket T1 (niżej).

### F2 — `GET /api/app/version?app=moments` → 500 "Corrupt update manifest" (Permission denied na APK manifest) · P2 · bug/ops

- **Wystąpienia:** 1.
- **Przykład:** `Dec 20 21:48:14` — `GET /api/app/version?app=moments` → 500; w logach
  `ERROR ethos-nas.routers.updates: Could not parse update manifest
  /opt/ethos-nas/apks/moments/app-debug.apk.update.json: [Errno 13] Permission denied`.
- **Przyczyna:** plik manifestu istnieje (`is_file()` → True), ale użytkownik services `ethos-nas`
  nie ma prawa odczytu do `/opt/ethos-nas/apks/moments/` → `read_text()` rzuca `PermissionError`,
  łapany jako `OSError` → 500 "Corrupt update manifest" (`backend/routers/updates.py:211-214`).
- **Skutek:** klient Android nie dowie się o aktualizacji Moments; mylący komunikat ("corrupt" zamiast
  "brak uprawnień").
- **Follow-up:** ticket T2 (niżej) — graceful degradation w kodzie + naprawa uprawnień katalogu apks.

### F3 — `pressure_guard` zalewa journal: 401 × WARNING "Memory pressure HARD" w 4 dni · P2 · task

- **Wystąpienia:** **401** (Dec 19: 134, Dec 20: 42, Dec 21: 104, Dec 22: 107, Dec 23: 14).
- **Przykład:** `Dec 22` — `"Memory pressure HARD — heavy work paused: Available memory is down to
  N.N% ..."` (top procesy: `strata-host`, `llama-server`, `qemu-system-x86_64`, `pi`).
- **Przyczyna:** `backend/services/pressure_guard.py:144` loguje `logger.warning` przy **każdym**
  cyklu pollingu pod twardą presją pamięci (powiadomienia są dedupe'owane kluczem
  `memory-pressure`, same logi nie). Host współdzieli RAM między ethos-nas, llama-server, VM QA i
  agenty — presja HARD to stan przewlekły, nie incydent.
- **Skutek:** ~100 linii/h w najgorsze dni; prawdziwe incydenty giną w szumie, `journalctl` i
  `/api/logs` mniej czytelne.
- **Follow-up:** ticket T3 (niżej) — throttling do przejść stanu / max raz na N minut.

### F4 — 81 × `POST /api/logs/ingest` → 401 z 192.168.50.16 (Marcins-MBP) · P2 · client po stronie właściciela

- **Wystąpienia:** 81 (Dec 22 09:01:06 → Dec 23 09:52:06; 80 z nich w oknie Dec 23 09:01–09:52,
  ~raz na 40 s — pętla retry). Ostatnie 401: `Dec 23 09:52:06`; w oknie ostatnich 10 min cicho.
- **Przyczyna:** klient na **Marcins-MBP** (192.168.50.16) wysyła ingest bez ważnego tokena/JWT i
  ponawia. Endpoint `/api/logs/ingest` wymaga uwierzytelnienia (`backend/routers/logs.py:297`) —
  serwer zachowuje się poprawnie (401). Z tego samego hosta są też udane ingesty
  (`Dec 19 15:02`, `Dec 21 09:28`), więc to nie stała konfiguracja, tylko proces z wygasłym/brakiem
  tokenu.
- **Skutek:** szum w logach auth; brak wpływu na działanie serwera.
- **Rekomendacja (poza repo):** zidentyfikować proces na MBP (log shipper / dev-tool wskazujący na
  `nas.myserver.pl`) i uzbroić go tokenem albo wyłączyć. Nie ma powierzchni w tym repo — brak
  ticketa; odnotowane jako finding dla właściciela.

### F5 — 31 × `GET /api/packages/jobs/job_b1484552b68e` → 404 po restarcie (stary job w pamieci) · P3

- **Wystąpienia:** 31, wszystkie Dec 22 (po resecie usługi 09:02:11).
- **Przyczyna:** job store jest w pamięci (`backend/services/package_jobs.py`); frontend
  kontynuuje polling joba utraconego przy restarcie i dostaje 404 aż do odświeżenia.
- **Skutek:** krótkotrwały szum 404; niski priorytet (jednorazowe, samoistne).
- **Rekomendacja:** bez ticketa — obserwacja; gdyby powtarzało się szerzej, rozważyć persist jobów
  lub przerwanie pollingu po 404 w `static/apps/packages.js`.

### F6 — hałas PAM przy każdym logowaniu (pam_lastlog.so, pam_group) · P3 · host-level

- **Wystąpienia:** 32 × `PAM unable to dlopen(pam_lastlog.so)` + 14 ×
  `pam_group(login:setcred): unable to set the group membership ... Operation not permitted`.
- **Przykład:** `Dec 19 10:36:53` (seed admina), `Dec 19 10:42:42` (login).
- **Skutek:** nieszkodliwe (logowanie działa — patrz też sekcja auth poniżej), ale zaśmieca journal
  przy każdej autoryzacji.
- **Rekomendacja:** host-level (pakiet `libpam-modules` / konfiguracja `/etc/pam.d`) — poza zakresem
  tego repo i tego ticketa; odnotowane dla właściciela.

## Observacje dodatkowe (bez findingu)

- **Restarty:** 6 startów w oknie (Dec 19 ×2, Dec 20 18:17, Dec 21 15:25, Dec 22 09:02, Dec 23
  08:50) — koreluje z wydawnictwami v2.58.x i pracą QA; brak crash-loopów, brak "Main process
  exited" poza kontrolowanymi stopami. Przy stopie Dec 22 09:02 systemd SIGKILL-ował wiszący proces
  potomny `sudo` — jednorazowe, bez powtórzeń.
- **Auth:** 123 × 401, z czego 81 to F4; pozostałe to rozproszone wygasłe sesje (`/api/auth/me`,
  `/api/system/status`, health-checki) — brak wzorca ataku/brute-force (brak serii prób logowania z
  jednego IP; `POST /api/auth/login` → 401 tylko 2×).
- **404 na `GET /api/files/list?path=/` (15×) i `/api/system/stats` (15×):** wyłącznie Dec 19
  10:42, jednorazowy burst ~6 min po restarcie — przejściowy, bez powtórzeń w kolejne dni.
- **5xx łącznie: 2** (F1, F2) — serwer w oknie był stabilny; głównym kosztem jest szum logów (F3, F4).

## Follow-up tickety (max 3, jeden surface każdy)

| Ticket | Finding | Zakres |
|---|---|---|
| T1 | F1 | `backend/routers/packages.py` (`_start_job`) + test — mapowanie `PackageError` na 409/503 |
| T2 | F2 | `backend/routers/updates.py` + uprawnienia `/opt/ethos-nas/apks` — graceful PermissionError |
| T3 | F3 | `backend/services/pressure_guard.py` + test — throttling logów HARD pressure |

F4/F5/F6: raport + rekomendacje (poza powierzchnią repo lub P3 bez powtórzeń).

## Status

- [x] Zebranie i analiza logów (journal 7-day okno, faktyczne 4 dni retencji)
- [x] Klasyfikacja: tracebacki, 5xx, 401/404, WARNING >5×, restarty, auth
- [x] Raport z ≥5 findings (liczby + timestampy + priorytety)
- [x] ≤3 follow-up ticketów
- [x] Zero zmian w kodzie/deployu w tym ticketcie