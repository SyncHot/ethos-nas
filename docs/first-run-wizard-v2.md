# First-run wizard v2 – plan

## Cel
Zastąpienie obecnego minimalnego `first-run-setup` wieloetapowym przewodnikiem: język → sieć → admin → udziały → updates, z resumable po refresh.

## Zakres
- In: wizard kroków z walidacją + skip, tworzenie admina, konfiguracja sieci, pierwszy share, wybór pakietów na start, podsumowanie końcowe, resumable.
- Out: linking kont cloud, migracja z obcego NAS.

## Pliki
- frontend/static/js/setup-wizard.js (nowy)
- backend/routers/setup.py – rozszerzyć o kroki
- frontend/index.html – panel setup

## Status
- [ ] Projekt UI
- [ ] Backend kroki
- [ ] Persist stanu
- [ ] QA VM gate