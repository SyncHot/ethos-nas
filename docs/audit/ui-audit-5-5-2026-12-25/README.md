# UI Audit [5/5] — zrzuty ekranu + weryfikacja runtime (#441, epik #436)

Data: 2026-12-25 · Środowisko: **QA VM** (`ethos-qa` @ 192.168.50.119:18190, APP_VERSION 2.58.67 —
różnica do hosta 2.58.68 to tylko docs/#483, wszystkie fixy UI ≤2.58.65 obecne) ·
Przeglądarka: headless Chromium (Playwright), desktop 1440×900, mobile 390×844 @2x (iPhone-ward).

## Zrzuty

| Plik | Ekran | Motyw |
|---|---|---|
| `01-login-light.png` | login (shell) | light |
| `02-desktop-light.png` | pulpit + topbar | light |
| `03-desktop-dark.png` | pulpit po toggle | dark |
| `06-settings-light.png` | okno Settings | light |
| `10-shell-mobile-light.png` | shell na 390 px | light |
| `11-pwa-notes-light.png` | PWA /notes (stan „Package missing → Install") | light |
| `12-pwa-notes-dark.png` | PWA /notes | dark |
| `11-pwa-music-light.png` | PWA /music | default PWA (dark surface) |

Pozostałe zrzuty (files dark, palette, overview, PWA videos/books/terminal) w `/tmp/ui-audit-441/`
(deterministyczne odtworzenie: skrypt Playwright opisany poniżej).

## Ograniczenia

- Instancja QA VM ma dane syntetyczne/empty — stany „empty" zamiast bogatej treści;
  pakiet `ethos-sticky-notes` nie jest zainstalowany na QA VM → /notes pokazuje prompt instalacji.
- Brak 2FA na koncie testowym; logowanie PAM kontem testowym `qa` (dane w `~/.config/ethos/test-password.env`, nigdy w artefaktach).
- Produkcja :9000 nietknięta; brak sekretów w zrzutach i komentarzach.

## Weryfikacja runtime fixów (zmierzone na QA VM)

| Fix | Metryka | Wynik |
|---|---|---|
| #463 viewport-fit | `meta[name=viewport]` shellа | `viewport-fit=cover` ✅ |
| #464 overflow 360 px | reguła `.fm-props-dialog` | `min-width: min(420px, 90%)` — brak gołego 420 px ✅ |
| #465 touch targety | bbox `.topbar-show-apps` @390 px | 44×44 ✅ |
| #466 focus ring | outline `.ui-btn.primary` / `.ethos-modal-btn.primary` | `#2563eb` (accent), **5.17:1** na `--surface-0` ✅ |
| #467 ikony klawiaturą | atrybuty `[data-action=desktop-icon]` | `role=button tabindex=0` ✅ |
| #468 reduced-motion | bloki `prefers-reduced-motion` w CSS | desktop 4 / progress 2 / login 2 ✅ |
| #471 radius | tokeny `--ui-radius-*` | obecne ✅ (typografia/spacing → reszta **#485**) |
| #472 kontrast toastów | fill `.toast.success/.error/.info` | `#15803d / #b91c1c / #1d4ed8` — wartości AA z raportu #437 ✅ |
| #478 `.ui-pill.error` | computed bg vs base pill | różny (`rgba(185,28,28,.08)` tone) ✅ |
| #480 spinner | `.ui-spinner` w ethos-ui.css + window-manager.js | 3 definicje/użycia, WM uses it ✅ |
| #481 sortowanie tabel | `th[data-sort]` w Services | 2 nagłówki sortowalne ✅ |

Sanity PIL (środnja luminancja / odchylenie): wszystkie 14 zrzutów renderuje treść
(std ≥ 9); polaryzacja motywów poprawna (light 227–240 vs dark 18–42).

## Odtworzenie

```bash
set -a; . ~/.config/ethos/test-password.env; set +a
.venv/bin/python /tmp/ui-audit-441/shoot.py    # zrzuty (BASE=ETHOS_TEST_BASE)
.venv/bin/python /tmp/ui-audit-441/verify.py   # pomiary runtime (JSON)
```