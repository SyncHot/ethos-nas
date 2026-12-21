# PWA / app inventory — duplikaty i kanał docelowy

Analysis-only zamykający #293 (ticket #311). Stan: 2026-12-21, HEAD `99a1438` (v2.57.65).
Bez zmian kodu — każda akcja idzie w child-ticketach listed below.

## Problem / Why (#293)

Użytkownik zgłosił, że w repo powstają równolegle nakładające się aplikacje (np. osobna apka
typu "Video Station" zamiast istniejącego już PWA), co podwaja koszt utrzymania i rozjeżdża UX,
oraz że istniejące PWA nie są wystawiane w package managerze — brak jednego kanału
instalacji/aktualizacji. Ten dokument inwentaryzuje wszystkie powierzchnie, mapuje nakładanie
się funkcji i zapisuje decyzję co do kanału docelowego.

## Inwentaryzacja

| Aplikacja | Typ | Ścieżki w repo | Nakładające się funkcje | Rekomendacja | Child ticket |
|---|---|---|---|---|---|
| Video Station (desktop) | natywny pakiet | `~/apps/compose/ethos-packages/ethos-video/` + router `backend/routers/video_station.py`, service `backend/services/video_metadata.py` | biblioteka wideo, odtwarzanie/transcode, resume — **wspólny backend** z `/videos` PWA i APK `ethos-video` | Zachować jako okno desktopowe; phone = `/videos` PWA; wystawić PWA w Package Center | #324 |
| Videos PWA (`/videos`) | core PWA | `frontend/static/videos/`, `frontend/sw.js`, `manifest-videos.webmanifest`, spec `docs/videos-pwa.md` | to samo co Video Station desktop (ten sam `/api/videos`) | Kanał docelowy na phone; wystawić w Package Center | #324 |
| ethos-video APK | Android APK | repo `ethos-video` (zewnętrzne), parity w `docs/parity-matrix.md` | player wideo — overlap z `/videos` PWA | PWA zastępuje APK na phone; APK tylko Android TV/legacy (decyzja już zapisana w `docs/videos-pwa.md`) | — (parity: `docs/parity-matrix.md`) |
| Music (desktop) | natywny pakiet | `~/apps/compose/ethos-packages/ethos-music/` + router `/api/music`, engine `ethos-music-engine` | player, playliste, radio, podcasty — **wspólny backend** z `/music` PWA | Zachować jako okno desktopowe; phone = `/music` PWA; wystawić PWA w Package Center | #323 |
| Music PWA (`/music`) | core PWA | `frontend/static/music/`, `manifest-music.webmanifest`, spec `docs/music-pwa.md` | to samo co Music desktop (ten sam `/api/music`) + offline downloads | Kanał docelowy na phone (APK ethos-music **retired** — nigdy nie wskrzeszać); wystawić w Package Center | #323 |
| Books (desktop) | natywny pakiet | `~/apps/compose/ethos-packages/ethos-books/`, spec `docs/books.md` | czytnik EPUB/PDF, audiobooki — **wspólny backend** z `/books` PWA | Zachować jako okno desktopowe (tylko desktop skanuje foldery); phone = `/books` PWA; wystawić PWA w Package Center | #325 |
| Books PWA (`/books`) | core PWA | `frontend/static/books/`, `manifest-books.webmanifest`, spec `docs/books-pwa.md` | czytanie/słuchanie + offline — ten sam store co pakiet | Kanał docelowy na phone; wystawić w Package Center | #325 |
| Sticky Notes (desktop + ribbon) | natywny pakiet | `~/apps/compose/ethos-packages/ethos-sticky-notes/`, spec `docs/sticky-notes.md` | noty/checklisty, Web Push — **wspólny store** przez package proxy z `/notes` PWA | Zachować (pełne zarządzanie + ribbon); phone = `/notes` PWA; wystawić PWA w Package Center | #326 |
| Notes PWA (`/notes`) | core PWA | `frontend/static/notes/`, `manifest-notes.webmanifest`, spec `docs/notes-pwa.md` | quick capture, offline queue, Web Push — ten sam store co pakiet | Kanał docelowy na phone; wystawić w Package Center (spójnie z kartą pakietu) | #326 |
| Terminal (desktop) | core app | `frontend/static/apps/terminal.js`, spec `docs/terminal.md` | shell/su/kontenery/AI CLI — **ten sam backend** WS `/ws/terminal/*` z `/terminal` PWA | Zachować jako okno desktopowe; phone = `/terminal` PWA; wystawić PWA w Package Center | #327 |
| Terminal PWA (`/terminal`) | core PWA | `frontend/static/terminal/`, `manifest-terminal.webmanifest`, spec `docs/terminal-pwa.md` | to samo co desktop terminal (ten sam backend) | Kanał docelowy na phone; wystawić w Package Center | #327 |
| Jellyfin / Plex | pakiet kontenerowy (3rd party) | `~/apps/compose/ethos-packages/jellyfin`, `.../plex`, spec `docs/media-server-packages.md` | biblioteka mediów z transcode — funkcjonalny overlap z Video Station | **Nie duplikat do scalania** — opcjonalne addony dla użytkowników chcących pełny media server; Video Station pozostaje lekką domyślną ścieżką | — |
| Photos / Moments | core app + Android APK | `frontend/static/apps/` (gallery), APK `ethos-moments` (zewnętrzne) | podgląd zdjęć web vs backup camera roll APK — komplementarne, nie duplikat | Bez zmian; parity w `docs/parity-matrix.md` | — |

## Wniosek z inwentaryzacji

**Nie ma prawdziwych duplikatów kodu do usunięcia.** Każda "para" (pakiet desktop ↔ PWA phone) dzieli
**jeden backend** (ten sam router/store) — to celowy podział powierzchni (desktop window manager
vs standalone phone document), nie duplikacja logiki. Prawdziwym problemem z #293 jest drugi
pkt: **PWA nie są wystawiane w Package Center**, więc użytkownik nie ma jednego kanału
instalacji/odkrywania. Rozwiązanie: półka PWA w Package Center (jeden ticket wzorca + cztery
naśladujące), bez usuwania czegokolwiek.

## Decyzja — kanał docelowy i kryteria wystawienia PWA w package managerze

**Kanał docelowy per domena:** pakiet natywny = powierzchnia desktopowa (pełne zarządzanie);
core PWA = phone/mobile (installable, offline, push). Backend zawsze współdzielony — żadnych
nowych osobnych apk typu "Video Station"; nowa funkcja phone trafia najpierw do istniejącego PWA
(lub nowo tworzonego tylko gdy domena nie ma backendu w core), nigdy jako osobna apka.

**Kryteria, kiedy PWA trafia do Package Center (mierzalne):**

1. **Offline + manifest:** PWA ma własny `manifest-*.webmanifest` (standalone, ikony 192/512 +
   maskable), jest precache'owany w `frontend/sw.js` i ma guard test (`tests/test_*_pwa.py`) —
   spełnione dla wszystkich pięciu obecnych PWA.
2. ** udokumentowana parity:** funkcje PWA są w `docs/parity-matrix.md` (CI-enforced przez
   `scripts/check_parity_matrix.py`) i nie ma otwartych ticketów parity dla tej domeny.
3. **Widoczność instalacji:** karta w Package Center otwiera URL PWA, pokazuje instrukcję
   add-to-homescreen/QR i stan "pinned" (localStorage) — weryfikowalne testem UI (Playwright).

PWA spełniające 1–3 trafiają na półkę "Phone apps" w Package Center; brak którykolwiek =
nie wystawiamy (karta byłaby martwa).

## Child tickety

| # | Powierzchnia | Zakres |
|---|---|---|
| #324 | `/videos` | wzorzec półki PWA w Package Center + karta /videos |
| #323 | `/music` | karta /music (naśladuje #324) |
| #325 | `/books` | karta /books (naśladuje #324) |
| #326 | `/notes` | karta /notes, spójność z kartą pakietu sticky-notes |
| #327 | `/terminal` | karta /terminal |

Kolejność: #324 pierwszy (ustala wzorzec), reszta po nim — każda jedna mała powierzchnia.
