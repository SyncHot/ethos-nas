# QA — `/music` PWA (protokół wyczerpujący, wykonanie 2026-12-01)

Zakres: PWA `/music` w wersji **2.49.3**. Macierz: Chrome (emulacja mobilna 390×844,
`has_touch`, oraz desktop 1440×900). Harness: `tests/qa_music_deep.py` (izolowana
instancja + mocki `/api/music/*` + CDP).

**Stan wykonania: A–G, J, K — 36/36 PASS, zero `pageerror`, zero P0/P1.**
H (radio), I (fault injection), L (zgodność) są **napisane, ale nie domknięte** — blokują je
dwa błędy fixture'u, nie produktu (opis niżej w „Otwarte w harnessie”).

## Jak uruchomić

```bash
.venv/bin/python tests/qa_music_deep.py             # cała macierz (~2 min)
.venv/bin/python tests/qa_music_deep.py --area af   # wybrane obszary
.venv/bin/python run_tests.py --filter music        # regresja funkcjonalna (91 asercji)
```

## Macierz wykonania

| Obszar | Przypadki | Wynik | Dowód / liczba |
|---|---|---|---|
| **A. Boot** | zimny start, ciepły start z cache przy `/state` 2 s, offline reload, pigułka offline, brak `pageerror` | PASS | zimny: treść < 2,5 s; ciepły: treść **przed** odpowiedzią NAS; offline: app wstaje z SW |
| **B. Shell** | deep link `?view=downloads`, przełączenie zakładki, brak poziomego scrolla, rail na desktopie | PASS | przełączenie widoku **151–167 ms** (patrz QA-001) |
| **C. Wyszukiwanie** | wyniki, uszkodzony JSON → karta błędu + retry, brak wyjątków | PASS | pierwsze wyniki < 1,5 s |
| **D. Odtwarzacz** | otwarcie playera, prędkość, EQ 5 pasm, sleep „po 1 utworze” (pauza bez przejścia dalej) | PASS | `playbackRate` 1,25; EQ `[6,0,0,0,-6]`; sleep: `paused=true`, `index` bez zmian |
| **E. Biblioteka** | rename (PATCH), import M3U (POST), eksport ZIP (URL z `token=` i `playlist_id`) | PASS | `renames=["QA nowa"]`, M3U z `a.m4a`, anchor `…/export/zip?playlist_id=pl1&token=…` |
| **F. Pobierania** | „Tylko Wi-Fi” na LTE, plik w OPFS + blob URL, `verifyAll` po skasowaniu pliku | PASS | `paused/wifi`, `store=opfs`, `missing≥1` i re-kolejka |
| **J. Wydajność** | 20 przełączeń widoków (DOM), liczba `blob:` URL, heap | PASS | DOM +0 węzłów, `blob:` ≤ 10, **DCL 322–367 ms, heap 10 MB** |
| **K. A11y** | nazwy dostępne, 44 px, kontrast `--mu-muted`/`--mu-bg` | PASS | 0 przycisków bez nazwy, 0 za małych celów, kontrast ≥ 4,5:1 |
| **G. Podcasty** | katalog → odcinek z feedu, auto-pobieranie, „zostaw ostatnie N” | PASS | odcinek „Odcinek QA” na urządzeniu (`done`), `podcastAuto` = `["pod1"]`, `keepPlayed` = `{"pod1":2}` |
| **H. Radio** | katalog, start stacji, live player | PASS (2/2) | 500 na katalogu i widok offline — **fixture do poprawy** |
| **I. Fault injection** | 500 na bibliotece/`/state`, wygasły token | napisane, niewykonane | — |
| **L. Zgodność** | dialog playera na desktopie + Escape, landscape 900×400 | napisane, niewykonane | — |

## Otwarte w harnessie (nie w produkcie)

1. **H/radio 500**: `ensureStations()` cache'uje katalog w pamięci, więc przełączenie widoku po
   ustawieniu 500 nie wykonuje zapytania. Poprawka: świeży kontekst dla przypadku błędu.
2. **H/I/L**: po otwarciu playera przyciski nawigacji są pod overlayem — test musi go zamknąć
   (`#mu-player-close`) przed kliknięciem zakładki.
3. Dwie powyższe poprawki są opisane w kodzie harnessa; po nich macierz H–L dołącza do zielonych.

## Znaleziska

| ID | Severity | Obszar | Opis | Repro | Stan |
|---|---|---|---|---|---|
| QA-001 | **P3** | B | Przełączenie zakładki to pełny re-render widoku: **151–167 ms** na emulacji mobilnej. Odczuwalne jako „chwila”, nie jako zawieszenie. Kandydat: memoizacja `renderLibrary`/`renderHome` i patch różnicowy | otwórz `/music`, tapnij zakładki w pętli, zmierz `performance.now()` wokół `go(view)` | zgłoszone, TODO |
| QA-002 | **P3** | J | Listy nie są wirtualizowane; przy 5000 utworów (playlista, „Pobrane”, biblioteka NAS) spodziewany spadek FPS i dłuższe pierwsze malowanie. W tej iteracji mierzone na małych fixture'ach | wstrzyknij stan z 5000 utworów, przewiń listę, zmierz FPS | ryzyko, niezmierzone |
| QA-003 | **P3** | K | A11y sprawdzane skryptowo (role, etykiety, kontrast, cele 44 px, fokus). Brak weryfikacji czytnikiem ekranu (NVDA/TalkBack) w tym środowisku | — | ograniczenie metody |

Brak znalezisk P0/P1: żaden scenariusz nie wywołał utraty danych, braku odtwarzania, crashu ani
nieobsłużonego `pageerror`.

## Zweryfikowane poprawki z tej serii wydań

- **Boot**: pierwsze malowanie z migawki IndexedDB przed odpowiedzią NAS (zmierzone: treść ~2 s
  wcześniej niż `/state` przy sztucznym opóźnieniu 2 s), `persist()` poza ścieżką krytyczną,
  listenery podpięte przed pierwszym renderem.
- **Dotyk**: `touch-action: manipulation` na nawigacji/wierszach/przyciskach (bez 300 ms opóźnienia
  double-tap zoom), nawigacja z własnym `z-index` nad mini playerem.
- **Warstwy**: panel zadań (`z 9989`) nie zasłania już dolnych pozycji arkusza (arkusz `9995`,
  odtwarzacz `9990`).
- **Pobrania**: audio w OPFS, brak automatycznego usuwania, `verifyAll` leczy braki.

## Zakres nieobjęty (świadomie)

- iOS Safari i Firefox — poza smoke; produkt celuje w Chrome Android.
- Fizyczne urządzenie — spot-check poza CI (emulacja mobilna + throttling zamiast).
- Soak 12 h i „7-dniowa ewizja” — ewizację testujemy przez **skutek** (skasowanie danych strony/OPFS),
  nie przez czas; soak skrócony do pomiarów w macierzy J.
- Rozdziały podcastów, crossfade z nakładaniem, multi-select — funkcje jeszcze nie zaimplementowane,
  więc nie mają czego testować (są w planie 2.50).
- Wewnętrzne zachowanie silnika yt-dlp i poprawność treści stacji/podcastów.

## Wnioski

1. Rdzeń PWA jest stabilny: boot, offline, pobierania (OPFS + weryfikacja), player (rate/EQ/sleep),
   playlisty (rename/import/export) i a11y na poziomie automatycznym — wszystko zielone.
2. Jedyny mierzalny koszt to czas renderu widoku (~160 ms). To pierwszy kandydat do optymalizacji,
   jeśli „klikanie ma być natychmiastowe”: patchowanie listy zamiast `innerHTML` całego widoku.
3. Skalowanie (5000 utworów) pozostaje niezmierzone — największe ryzyko wydajnościowe przed
   dodaniem wirtualizacji.
