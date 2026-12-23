# QA — `/music` PWA (protokół wyczerpujący, wykonanie 2026-12-01)

Zakres: PWA `/music` w wersji **2.49.3**. Macierz: Chrome (emulacja mobilna 390×844,
`has_touch`, desktop 1440×900, landscape 900×400). Harness: `tests/qa_music_deep.py`
(izolowana instancja + mocki `/api/music/*`). **Wynik: 57/57 PASS**, zero `pageerror`,
zero P0/P1 — jedno zachowanie zapisane jako znane P3 (QA-004).

## Jak uruchomić

```bash
.venv/bin/python tests/qa_music_deep.py             # cała macierz (~2 min)
.venv/bin/python tests/qa_music_deep.py --area af   # wybrane obszary
.venv/bin/python run_tests.py --filter music        # regresja funkcjonalna (91 asercji)
.venv/bin/python tests/test_music_play_src.py     # regresja #384: playSrc → proxy dla zewnętrznego audio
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
| **M. Share target + Diagnostyka** | arkusz z linku YouTube, akcje pobierania/playlisty, ekran diagnostyki (trwałość, magazyn, boot, SW, kopiowanie raportu) | PASS | 6/6; arkusz i ekran bez `pageerror` |
| **G. Podcasty** | katalog → odcinek z feedu, auto-pobieranie, „zostaw ostatnie N” | PASS | odcinek „Odcinek QA” na urządzeniu (`done`), `podcastAuto` = `["pod1"]`, `keepPlayed` = `{"pod1":2}` |
| **H. Radio** | katalog, start stacji, live player, 500 na katalogu + retry, widok offline | PASS | cache katalogu w pamięci — 500 testowany na świeżym kontekście (jak realny cold start) |
| **I. Fault injection** | 500 na bibliotece NAS, 500 na `/state` (cache + banner), zły token | PASS | karta błędu z retry; aplikacja wstaje z migawki; QA-004 (patrz wyżej) |
| **L. Zgodność** | player na 1440 px (panel boczny), Escape, landscape 900×400 (rail, bez scrolla) | PASS | `{w:460, right:0}` = panel dokowany; Escape zamyka; rail `column` |

## Uwagi harnessu (rozwiązane)

- Katalog stacji jest cache'owany w pamięci, więc przypadek 500 wymaga **świeżego kontekstu** —
  dokładnie jak realny cold start. Zrobione.
- Po otwarciu playera nawigacja jest pod overlayem: test zamyka player (`#mu-player-close`) przed
  kliknięciem zakładki. Zrobione.
- Na 1440 px player jest **panelem bocznym** (≥1200 px), a nie dialogiem — asercja sprawdza oba
  warianty (panel dokowany albo dialog wycentrowany).

## Znaleziska

| ID | Severity | Obszar | Opis | Repro | Stan |
|---|---|---|---|---|---|
| QA-001 | **P3** | B | Przełączenie zakładki to pełny re-render widoku: **151–167 ms** na emulacji mobilnej. Odczuwalne jako „chwila”, nie jako zawieszenie. Kandydat: memoizacja `renderLibrary`/`renderHome` i patch różnicowy | otwórz `/music`, tapnij zakładki w pętli, zmierz `performance.now()` wokół `go(view)` | zgłoszone, TODO |
| QA-002 | **P3** | J | Listy nie są wirtualizowane; przy 5000 utworów (playlista, „Pobrane”, biblioteka NAS) spodziewany spadek FPS i dłuższe pierwsze malowanie. W tej iteracji mierzone na małych fixture'ach | wstrzyknij stan z 5000 utworów, przewiń listę, zmierz FPS | ryzyko, niezmierzone |
| QA-003 | **P3** | K | A11y sprawdzane skryptowo (role, etykiety, kontrast, cele 44 px, fokus). Brak weryfikacji czytnikiem ekranu (NVDA/TalkBack) w tym środowisku | — | ograniczenie metody |
| QA-004 | **P3** | I | **Zniekształcony token** („expired.token.value”) nie jest odrzucany przy starcie: `authed()` sprawdza tylko `exp`, więc powłoka się renderuje, a pierwsze 401 odsyła do logowania. Wygały, poprawnie podpisany token działa jak trzeba | ustaw `localStorage.token = 'expired.token.value'`, przeładuj — widać shell zamiast logowania | znane, TODO |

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
- **CSP a proxy mediów (#384, v2.58.16)**: niepobrane enklouzy podcastów grają przez
  `/api/music/episode-audio?url=…&token=…` (guard `tests/test_music_play_src.py`); zewnętrzne
  `<audio src="https://…">` jest blokowane przez CSP `media-src`.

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

## Pakiet `ethos-music` (okno desktopowe)

UI pakietu jest osobnym plikiem (`~/apps/compose/ethos-packages/ethos-music/frontend/app.js`) i ma
własny harness wydajnościowy — nie potrzeba NAS-a ani instalacji pakietu:

```bash
.venv/bin/python tests/qa_package_music.py          # 127 przypadków
.venv/bin/python tests/qa_package_music.py --json   # wynik maszynowy
```

Harness serwuje `app.js` z podstawionym `ctx`, mockuje wszystkie `/api/music/*` i mierzy: boot z
biblioteką 2 000 polubień, otwarcie kolekcji 2 000 utworów, doładowywanie listy przy scrollu,
`loading="lazy"` na okładkach, zachowanie pozycji scrolla po re-renderze, liczbę przebudów pełnego
playera i listenerów `window` po 10 zmianach utworu, debounce filtrów radia/podcastów oraz sekcję
„Pobrane na NAS” (play-all, usuwanie, filtr), zmianę nazwy playlisty, listę rozdziałów
odcinka, chip prędkości i próg 5 s dla historii odtwarzania, edycję kolejki (przesuwanie,
usuwanie, czyszczenie), zmianę kolejności playlisty z zapisem `PATCH …/order`, import M3U,
eksport ZIP, arkusz wyłącznika czasowego (w tym „koniec utworu”), prędkość per podcast,
potwierdzenia usuwania (`ctx.modal.confirm`, także anulowanie), głośność i wyciszenie,
`setPositionState` w Media Session, serduszko w mini-playerze, wznawianie odcinków
(zapis pozycji, toast, „Zacznij od początku”, plakietka „przesłuchane”), serduszko radia
bez przebudowy listy, sortowanie i grupowanie biblioteki NAS oraz skróty `/`, `L`, `?`,
boot z kopii w `localStorage` (stale-while-revalidate) i jej wymiana po odpowiedzi sieci,
zapis „przesłuchane”, półka „Kontynuuj słuchanie”, filtry odcinków, dialogowa semantyka
playera i kolejki (fokus, Escape, `aria-live`), skrót `M` i ponowienie listy NAS,
gesty (swipe w prawo = polubienie, w lewo = akcje, długie przytrzymanie = menu, swipe
góra/dół na mini-pasku i playerze), przeciąganie za uchwyt w playliście i kolejce
(z `Alt+↑/↓` i Escape), serduszka na wierszach, filtr „Tylko polubione” i sortowanie
polubionych oraz siatki playlist, swipe zakładek/okładki/mini-paska/kart, auto-scroll
i wskaźnik upuszczenia przy przeciąganiu, „Cofnij kolejność”, wspólny stan polubień
(karta, wiersz, mini-pasek, kafelek) i chipy „Tylko polubione” w NAS i odcinkach,
przewijanie z mini-playera, rail 218 px na szerokim oknie i kafelki liczb na starcie.

Wynik baseline'u 1.0.3 → 1.1.0: kolekcja 2 000 utworów **542 ms → 68 ms** (chunki po 120 +
`content-visibility`), pełny player **20 → 10** przebudów i **+20 → 0** listenerów na 10 zmian
utworu, filtr radia **33 ms → 0 ms** na klawisz (debounce + memoizacja `foldPl`).
