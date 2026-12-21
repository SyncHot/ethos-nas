# Audyt UX/UI — Storage (Core, desktop app) · 2026-12-21

Ticket: #69 · Powierzchnia: desktop app `frontend/static/apps/storage.js` (okno window-manager,
5 sekcji shella: Disks / Partitions / USB / Snapshots / Users).
Endpointy: `/api/storage/{disks,partitions,usb}`, `/api/storage/usb/*` (POST, admin),
`/api/storage/snapshots*` (admin), `/api/users/usage`.

## Metodologia

- Środowisko: QA VM `ethos-qa` (192.168.50.119, `:18190`), użytkownik `qa` (admin), build
  v2.57.46 — od v2.57.46 do HEAD (`d7e4c79`, v2.57.47) nie zmieniono żadnego pliku powierzchni
  Storage (`git diff --name-only v2.57.46..HEAD` → tylko terminal docs/css/tests + wersja),
  więc UI na VM odpowiada kodowi HEAD dla tej powierzchni. Token przez realny login w UI
  (`#loginOverlay`).
- Playwright (Chromium): desktop 1440×900. Widoki × motywy (light/dark przez klasę `html` +
  `ethos-theme`): disks, partitions, usb, snapshots, users × 2 = 10 zrzutów + maximized = 11
  w `shots/`.
- Checki automatyczne (`results.json`): otwarcie okna przez `openApp('storage')`, ładowanie
  każdej sekcji (skeleton → content, status pill), refresh dysków, window-manager
  (maximize zmienia rozmiar, minimize, restore z taskbara, close usuwa okno), pageerror +
  console.error przez cały przebieg, statyczny audyt hardcode'owanych kolorów w `storage.js`.
- Stany sekcji zweryfikowane też przez DOM (status/empty/panels/rows): disks = 2 panele
  (2 wirtualne dyski), partitions = tabela 2 wierszy, usb = empty-state (VM bez pendrive'a),
  snapshots = empty-state (brak btrfs/zfs), users = 1 Konto.

Wynik: **18/18 realnych checków PASS** (2 „FAIL" z surowego skryptu to artefakty warunków
skryptu, nie UI: patrz Observations), **0 `pageerror`**. `console.error`: tylko 401
`/api/auth/me` przed logiem (sonda sesji — oczekiwane) i dwa 404 sond shella desktopu
(`/api/packages/desktop/layout`, `/api/appearance/wallpaper`) — spoza powierzchni Storage,
pre-existing przy loginie.

## Findingi

### F1 · Średni · Role-aware UI dla non-admin → #271

`storage` nie ma wpisu w `APP_MIN_ROLE` (`core/registry.js`) — apkę widzi każdy zalogowany
user, a backend egzekwuje role asymetrycznie (GET disks/partitions/usb open; wszystkie POST
USB + snapshots* `require_admin`). W `storage.js` nie ma żadnego checku roli, więc dla
non-admina: zakładka **Snapshots** kończy surowym 403 w generycznej karcie błędu (Users tab
ma już przyjazny wzorzec `err?.status === 403` → „Admin access required"), a zakładka **USB**
pokazuje wszystkie przyciski destrukcyjnych akcji (Mount/Format/Rename/Partition/Initialize/
Delete), których klik kończy się toastem 403. Zweryfikowane z kodu (backend + frontend);
live na koncie non-admin nie testowano (inwazyjne tworzenie konta na QA VM).
Ticket: **#271** (bug + testing). Decyzja z audytu: apka zostaje open dla wszystkich,
gate'owane są akcje/sekcje admin-only w UI.

### F2 · Średni · Brak progress feedback dla długich operacji USB → #272

Format / Partition / Initialize / Relabel to synchroniczne POST-y (`mkfs`/`parted` w
`asyncio.to_thread`, odpowiedź blokuje się do końca). `usbPostAction` zamyka modal i nie
pokaże nic — bez `core/progress.js`, bez busy-state — dopóki operacja (potrafiąca trwać
dziesiątki sekund) nie wróci. Hard rule repo: długie akcje raportują przez `startTask`.
Mount/Unmount/Delete mają partial (disable przycisku); poprawny wzorzec w repo istnieje:
snapshot restore (`_trackSnapshotOp` + polling ops). Ticket: **#272** (feature + testing,
minimalnie frontend-only).

## Observations (bez ticketu — decyzje udokumentowane)

- **Przepływy end-to-end**: login → desktop → `openApp('storage')` → wszystkie 5 sekcji
  ładują się skeleton→content ze statusem; refresh dysków przerysowuje. Empty-states
  (USB bez device, snapshots bez btrfs/zfs) mają czytelne ikony + podpowiedzi.
- **Stany ładowania/błędów**: każda sekcja ma `skeletonRows` → content/errorState z retry
  (`wireStateActions`) i status pill; 0 cichych failów (0 pageerror). Dwa artefakty skryptu:
  (1) „snapshots loads" FAIL — mój warunek czekał na non-empty status, a empty-state celowo
  ustawia `setStatus('')` (kosmetycznie niespójne z innymi sekcjami — dekoracyjne, bez ticketu);
  (2) „hardcoded hex" FAIL — trafienie `#144` to odnośnik do ticketa w komentarzu, nie kolor.
- **Obsługa okien**: open/close/resize/maximize/minimize/restore-z-taskbara działają;
  focus/z-order standardowo (window-manager); restore snapshot ma progress przez
  `core/progress.js`; header/status pill zgodne ze shellem (`mountShell`).
- **Spójność stylów**: `storage.js` używa wyłącznie tokenów (`var(--text-2)`, `var(--ui-bad)`,
  `var(--text-3)`), 0 hardcode'owanych kolorów (hex/rgba); metryki `.ui-*` z shella
  (rail 218 px, paddingi, panele 15 px, tabele 11 px) — app budowany w całości na `mountShell`
  + `ui-panel/ui-table/ui-tag/ui-bar`, light+dark bez zastrzeżeń. Inline style w modalach
  to wyłącznie spacing/font-size na tokenach (wzorzec #81).
- **Uprawnienia**: patrz F1 (#271). GET disks/partitions/usb dla każdego zalogowanego usera
  (model/name/mountpoint) — read-only metadata, uznane za akceptowalne w audycie UX; jeśli
  security review uzna za wyciek, to decyzja backendowa poza tym ticketem.
- **XSS**: wszystkie dane z systemu przechodzą przez `escapeHtml`/`escapeAttr`; akcje wiązane
  przez `data-class` + addEventListener (bez innerHTML na danych).
- **Dialogi USB (format/init/partition/mount/relabel)**: QA VM nie ma pendrive'a — flow
  dialogów zweryfikowany z kodu (`showConfirm`/`showFormModal`, danger flag, walidacja pustego
  labela, Escape contract z `core/modal.js`); empty-state USB sfotografowany live.
- **Snapshots restore**: browse po snapshocie (nawigacja katalogów, Up, checkboxy, dest) +
  rollback z potwierdzeniem i safety-net opisem w komunikacie — code-reviewed; brak
  btrfs/zfs na VM uniemożliwia live.

## Artefakty

- `shots/` — 11 zrzutów: 5 sekcji × light/dark + storage-maximized-light.
- `results.json` — surowe wyniki checków (name/ok/detail) + console/pageerrors.
- Skrypt audytowy tymczasowy (`/tmp/storage-audit/audit.py`, nie commitowany — metodologia
  powyżej odtwarzalna; login przez realny formularz, bez mocków).
