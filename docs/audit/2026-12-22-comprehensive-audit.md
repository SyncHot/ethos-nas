# EthOS NAS — kompleksowy audyt (backend / frontend / security / jakość)

Data: 2026-12-22 · Ticket: #328 · Zakres: wyłącznie odczyt + pomiary, **zero zmian w kodzie/konfiguracji**.

## Metodologia i środowisko pomiarów

- **Backend latencja:** lokalna instancja dev (`uvicorn backend.main:app`, `:9001`,
  `ETHOS_DATA_DIR=/tmp/ethos-audit-data`, `ETHOS_DEBUG=true`), token JWT wygenerowany przez
  `backend.routers.auth._create_token` (rola admin). Po 15 prób na endpoint, p50/p95 z
  `time.perf_counter()`. Host: qwen4 — liczby absolutne zależą od sprzętu, relacje tak.
- **Backend blocking-I/O:** skan AST (`ast.AsyncFunctionDef` → wywołania `time.sleep` / `open()` /
  `requests.*`) po całym `backend/` — wykluczając helpery wołane przez `asyncio.to_thread`.
- **Frontend:** rozmiary plików (`du`/`wc -c`), lista skryptów startowych z `frontend/index.html`,
  graf importów `app.js`.
- **Security/dependencies:** `pip-audit 2.10.1 -r requirements.lock` (OSV), skan repo pod klucze
  prywatne/sekrety (`git ls-files | grep`), przegląd `backend/main.py` (CSP/CORS/headers),
  `backend/config.py` (JWT bootstrap), `.env.example`.
- **Jakość:** liczniki (`wc -l`, `grep`), konfiguracja `ruff.toml` / `pyrightconfig.json` /
  `pytest.ini`, inwentarz testów.

Podsumowanie twardych liczb: **509** ścieżek `/api/*` w jednym procesie · **61** plików routerów
(21 699 LOC) + **52 690** LOC w `backend/services/` · **262** pliki testowe · **63** pakiety w
`requirements.lock` · **68** znanych podatności w 9 pakietach · **1,18 MB** skryptów vendor
ładowanych synchronicznie przy starcie SPA.

---

## 1. Backend

### B-1 · `/api/system/status` — najwolniejszy zmierzony endpoint (p95 9,7 ms)

- **Lokalizacja:** `backend/routers/system.py:151` (`get_system_status`).
- **Miara:** p50 **8,7 ms** / p95 **9,7 ms** — ~10× wolniej od pozostałych zmierzonych endpointów
  (reszta ≤ 1,8 ms). Dwa sekwencyjne przeskoki `asyncio.to_thread`: `collect_system_stats()`
  (pełny snapshot psutil: cpu/mem/swap/disk/net/temps) + `gpu_host.probe()` (cache 60 s; miss
  woła `docker info`).
- **Ocena:** nice.
- **Następny ticket:** „perf(system): równoległe próby snapshotu statusu" — ~2 pliki
  (`backend/routers/system.py`, test).

### B-2 · `/api/files/universal-search` — ciężki payload bez projekcji pól

- **Lokalizacja:** `backend/routers/files_search.py:67–120`.
- **Miara:** zapyanie jedznakowe `q=x` → odpowiedź **95 968 B** (do 500 wyników/korzeń,
  `le=2000`); p50 7,3 ms / p95 7,8 ms. Pełne rekordy plików bez paginacji kursorowej i bez
  projekcji pól — na telefonie/PWA to główny koszt transferu.
- **Ocena:** ważne.
- **Następny ticket:** „perf(files): paginacja + slim fields w universal-search" — ~3 pliki
  (`backend/routers/files_search.py`, `services/search_service.py`, frontend).

### B-3 · Upload sync — blokujące zapisy na pętli zdarzeń

- **Lokalizacja:** `backend/routers/sync.py:129–137` (`api_upload`).
- **Miara:** `fh.write(chunk)` wykonywane **synchronicznie w pętli asyncio** dla każdego chunka
  strumienia (`async for chunk in request.stream()`). Na wolnym/mountowanym wolumenie każdy zapis
  blokuje cały proces (wszystkie sesje). Skan AST: to jedyny znaleziony przypadek zapisu pliku
  in-loop (poza `files.py:422`, który już działa w wątku).
- **Ocena:** ważne.
- **Następny ticket:** „perf(sync): bufor uploads przez executor" — ~2 pliki
  (`backend/routers/sync.py` + test).

### Zweryfikowane czysto (-backend)

- Skan AST: **0** wywołań `time.sleep` wewnątrz `async def` w całym `backend/` (wszystkie ~20
  wystąpień siedzi w synchronicznych helperach wołanych przez `to_thread`/wątki tła).
- docker-py: 23 wywołania `asyncio.to_thread` w `routers/docker.py`; `client.ping()` (`docker.py:68`)
  jest jednorazową inicjalizacją leniwego klienta — koszt tylko przy pierwszym zapytaniu.
- Brak `json.dump(` w routerach (reguła `json_store` trzyma się linii).

---

## 2. Frontend

### F-1 · ~1,18 MB skryptów vendor ładowanych synchronicznie przy starcie

- **Lokalizacja:** `frontend/index.html` (45 tagów `<script src="/static/vendor/…">`).
- **Miara:** suma **1 181 939 B** skryptów vendor startowych, w tym: `tailwind.js` **407 KB**
  ( kompilator JIT działający w runtime), `xterm.js` **289 KB** + addon-fit (tylko okno Terminal),
  CodeMirror core **170 KB** + **30 modów języków** + ~25 addonów (tylko okno Edytora kodu),
  `marked` + `purify`. Łącznie ~870 KB to kod rzadko użytych okien.
- **Ocena:** ważne.
- **Następny ticket:** „perf(frontend): lazy-load vendorów terminal/edytora" — ~3 pliki
  (`index.html`, `apps/terminal.js`/`code-editor.js` z dynamicznym importem).

### F-2 · 3,7 MB z 6,3 MB statyki to vendor; największy akcept 1,09 MB

- **Lokalizacja:** `frontend/static/vendor/`.
- **Miara:** vendor = **3,7 MB / 6,3 MB** (59%) statyki; pojedyncze pliki: `pdf.worker.min.js`
  **1 087 212 B**, `hls.min.js` **623 915 B**, `epub.min.js` **223 875 B**. Część ładowana
  leniwie (przeglądarka PDF), ale to główny cel optymalizacji rozmiaru instalacji/PWA.
- **Ocena:** nice.
- **Następny ticket:** „perf(frontend): audyt i cięcie payloadów vendor" — ~2 pliki
  (inwentarz + `sw.js` precache list).

### F-3 · Monolit `settings.js` (176 KB)

- **Lokalizacja:** `frontend/static/apps/settings.js`.
- **Miara:** **179 985 B** w jednym pliku — największy moduł aplikacji (next: `videos.js`
  104 KB). Koszt parse/eval przy otwarciu Ustawień + utrudnia przeglądanie.
- **Ocena:** nice.
- **Następny ticket:** „refactor(frontend): podział settings.js na moduły" — ~6 plików.

---

## 3. Security / zależności

### S-1 · 68 znanych podatności w 9 pakietach (pip-audit / OSV)

- **Lokalizacja:** `requirements.lock` (63 pakiety), audyt `pip-audit 2.10.1 -r requirements.lock`.
- **Miara:** **68 wpisów podatności / 9 pakietów**: `pillow==12.3.0` → **43 CVE** (fix `13.0.0`;
  Pillow parsuje zaufane-nie-bezpieczne obrazy z uploadów — to najpoważniejszy wektor),
  `pyasn1==0.6.3` → 10, `anyio==4.14.1` → 3 (fix 4.14.2), `urllib3==2.7.0` → 3 (fix 2.8.0),
  `certifi`, `dnspython`, `ecdsa`, `python-jose` (PYSEC-2026-4298, bez fixa), `cryptography==49.0.0`
  → 2 (fix 50.0.0).
- **Ocena:** krytyczne (Pillow — parsowanie obrazów z sieci; reszta — ważne).
- **Następny ticket:** „deps: bump Pillow→13.x i odśwież lock" — ~2 pliki
  (`requirements.txt`, `requirements.lock`) + test smoke.

### S-2 · Górne ograniczenia wersji blokują poprawki bezpieczeństwa

- **Lokalizacja:** `requirements.txt` (`Pillow>=10.0.0,<13`, `cryptography>=42.0.0,<50`).
- **Miara:** 2 z 9 z podatnych pakietów mają fix **powyżej** sufitu (`<13` blokuje fix 13.0.0 dla
  Pillow; `<50` blokuje 50.0.0 dla cryptography) — `pip-audit --fix` nie da się zastosować bez
  złamania konwencji pinów.
- **Ocena:** ważne.
- **Następny ticket:** „deps: poluzuj sufitty tam, gdzie istnieją fixy" — 1 plik
  (`requirements.txt`) + komentarz uzasadniający.

### S-3 · CSP `style-src 'unsafe-inline'`

- **Lokalizacja:** `backend/main.py:695–714` (`SECURITY_HEADERS`).
- **Miara:** 1 dyrektywa osłabiająca ochronę przed XSS (inline style wymuszone Tailwind CDN/JIT +
  dynamiczne style aplikacji). Pozostałe nagłówki są obecne i sensowne: `nosniff`,
  `X-Frame-Options: SAMEORIGIN`, `frame-ancestors 'self'`, `object-src 'none'`.
- **Ocena:** nice (przy braku innych luk XSS to defense-in-depth).
- **Następny ticket:** „security(frontend): eliminacja unsafe-inline ze style-src" — ~4 pliki.

### S-4 · Brak hashy w `requirements.lock`

- **Lokalizacja:** `requirements.lock`.
- **Miara:** **0** z 63 wpisów ma `--hash` — brak gwarancji integralności łańcucha dostaw przy
  instalacji na serwerze (`pip install -r` pobiera z PyPI bez weryfikacji).
- **Ocena:** nice.
- **Następny ticket:** „deps: hash-pin requirements.lock + check w CI" — ~2 pliki.

### Zweryfikowane czysto (security)

- **0** kluczy prywatnych w plikach śledzonych przez git (`git ls-files | grep "BEGIN.*PRIVATE KEY"`).
- JWT: placeholder `change-this-in-production` używany **wyłącznie** przy jawnym
  `ETHOS_ALLOW_INSECURE=1`; bootstrap generuje losowy sekret i zapisuje w `<DATA_DIR>/jwt_secret`
  (0600) — `backend/config.py:50–63`.
- CORS: nigdy `*` — prod z `ALLOWED_ORIGINS`, dev z regexem loopback (`main.py:431–444`, follow-up
  audytu S6).
- Brak wzorców sekretów (12+ znakowych literalnych value przy `password/secret/token/api_key`)
  w `backend/`, `frontend/static/core/`, `scripts/`, `deploy/`.

---

## 4. Jakość kodu / testy

### Q-1 · Brak pomiaru pokrycia testami

- **Lokalizacja:** `pytest.ini`, `run_tests.py`, brak `.coveragerc`/konfiguracji coverage.
- **Miara:** **262** pliki testowe przy 74 389 LOC backendu — pokrycie krytycznych ścieżek
  (auth, path_scope, uploads) **nierozpoznane**; nikt nie wie, czy zmiana w routerze dotyka
  testu.
- **Ocena:** ważne.
- **Następny ticket:** „test: pomiar coverage dla backend/services + raport CI" — ~3 pliki.

### Q-2 · Minimalny zestaw reguł lintera/type-checkera

- **Lokalizacja:** `ruff.toml` (tylko `F821/F811/F823`), `pyrightconfig.json` (`basic`).
- **Miara:** 3 kategorie reguł na 74 389 LOC backendu; świadoma decyzja („permanently red linter
  is ignored" w komentarzu `ruff.toml`), ale surface dla realnych defektów remains unlinted.
- **Ocena:** nice (udokumentowane).
- **Następny ticket:** „chore: przyrostowe rozszerzanie reguł ruff o domain-clean" — ~2 pliki.

### Q-3 · 63 znaczniki TODO/FIXME w kodzie

- **Lokalizacja:** `backend/` + `frontend/static/` (grep, bez `.venv`).
- **Miara:** **63** occurrence `TODO|FIXME|XXX` — signał nieudokumentowanych długów rozproszonych
  po kodzie zamiast w trackerze.
- **Ocena:** nice.
- **Następny ticket:** „chore: triage TODO/FIXME → tickety Forgejo" — 1 plik (docs) + issue.

---

## Proponowana kolejność następnich ticketów

1. **S-1** deps: bump Pillow→13.x + refresh lock (krytyczne, ~2 pliki)
2. **B-3** perf(sync): bufor uploads przez executor (ważne, ~2 pliki)
3. **F-1** perf(frontend): lazy-load vendorów terminal/edytor (~3 pliki)
4. **S-2** deps: poluzuj sufitty blokujące fixy (1 plik, może iść z S-1)
5. **B-2** perf(files): paginacja universal-search (~3 pliki)
6. **Q-1** test: coverage backend/services (~3 pliki)
7. reszta nice-to-have wg uznania

*Wygenerowane w ramach #328; diff ogranicza się do `docs/audit/`.*
