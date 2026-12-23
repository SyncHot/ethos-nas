# Audyt parity: ethos-nas vs Synology DSM, QNAP QTS, TerraMaster TOS

Data: 2026-12-23 · Ticket: #351 · Zakres: audyt odczytowy (bez zmian w `backend/services/`)
Metoda: inwentaryzacja własna z kodu (`backend/services/`, routery, `docs/ops.md`, `docs/backup.md`,
`docs/packages.md`, `docs/docker-manager.md`) + znajomość funkcji DSM 7 / QTS 5 / TOS 5.
Statusy: **mamy** / **częściowo** / **brak** — zawsze z perspektywy ethos-nas; kolumny dostawców
porawnują, czy luka jest realna (dostawca też tego nie ma → parity, nie luka).

## Tabela obszarów

| # | Obszar | ethos-nas | Synology DSM | QNAP QTS | TerraMaster TOS | Uzasadnienie (1 linijka) |
|---|--------|-----------|--------------|----------|-----------------|---------------------------|
| 1 | Storage / RAID i migracja poziomu | **częściowo** | mamy | mamy | częściowo | `raid_service.py` raportuje tylko stan mdadm z `/proc/mdstat` (read-only, bez tworzenia/migracji array); A/B image OS (`os_image_service.py`) to inna warstwa. Synology/QNAP mają kreatory pul i migrację poziomu. |
| 2 | Snapshoty + recycler per-share | **częściowo** | mamy | mamy | częściowo | `snapshot_service.py` (btrfs/zfs, browse+restore) i `trash_service.py` (per-**user**, nie per-share) istnieją; brakuje recyclera per-ftp-share i snapshotów per-share z UI. |
| 3 | Backup hybrydowy (HBS / HBS / TOS backup) | **mamy** | mamy | mamy | częściowo | `backup_engine.py` (rsync hardlink snapshots, Docker projects, verify/restore) + `backup_remote.py` (rclone offsite z historią i prune) + `backup_scheduler.py` (catch-up, digest) pokrywają rdzeń HBS; brak backupu Time Machine / agenta innej marki. |
| 4 | Udziały SMB/NFS/iSCSI | **częściowo** | mamy | mamy | częściowo | `shares_service.py` zarządza wyłącznie Samba (`smb.conf` + testparm); NFS i iSCSI absent → tickety **#355** (NFS) i **#354** (iSCSI). |
| 5 | Sieć i firewall (geo-IP, kwoty, blokady) | **częściowo** | częściowo | częściowo | częściowo | `access_control_service.py` (UFW+reguły), `autoban_service.py` (temp deny z failed logins), `ddns_service.py`, pakiet WireGuard (`docs/vpn.md`) — mamy rdzeń; geo-IP nie ma go **żaden** z dostawców native → parity, brak ticketu; kwoty transferu per-IP też brak u wszystkich. |
| 6 | Tożsamość i dostęp (2FA/TOTP, sesje urządzeń, audyt logowania) | **mamy** | mamy | mamy | częściowo | PAM→JWT + `totp_service.py` (RFC 6238, recovery kody), `session_service.py` (rejestr sesji, revocation per-device, token epoch), `audit_service.py` (unified security trail) — pełna parity z DSM/QTS. |
| 7 | Aplikacje i kontenery | **mamy** | mamy | mamy | częściowo | Docker Manager (`docker_ops.py`, `compose_service.py`) + Package Center (podpisane paczki, prywatne venvy, `docs/packages.md`) — Package Center to przewaga nad TOS; DSM Container Manager / QTS Container Station funkcjonalnie równoległe. |
| 8 | Media / zdjęcia | **mamy** | mamy | mamy | częściowo | Photos (`gallery_*`: ML faces/geo/albums, private/encrypted), Moments (highlights), Video Station (HLS/transcode/subtitles/TMDB), Music — pokrywa Synology Photos + QNAP QuMagie; TOS słabszy. |
| 9 | Monitoring dysków i alerty | **częściowo** | mamy | mamy | częściowo | `health_monitor_service.py` (próg dysków, failed systemd units, probe `smartctl` pass/fail) → Notification Center; brakuje planowanych testów S.M.A.R.T. i historii per-disk, które ma DSM/QTS. |
| 10 | Dostęp mobilny / zdalny | **mamy** | mamy | mamy | częściowo | 3 PWA (`/notes`, `/videos`, `/music`) + 2 APK (moments, video) z parity-matrix, DDNS, pakiet WireGuard, `share_links_service.py` (tokenized public links) — równoległe z DS file/Qfile. |

## Podsumowanie luk

| Luka | Status u dostawców | Decyzja |
|------|--------------------|---------|
| NFS exports | mamy u wszystkich 3 | Ticket **#355** |
| iSCSI targety | Synology/QNAP mamy, TOS częściowo | Ticket **#354** (z ocena wykonalności — root-level tooling) |
| geo-IP firewall | brak native u wszystkich 3 | **parity — brak ticketu** (nie tworzymy luki, której nie ma u konkurencji) |
| kwoty transferu per-IP | brak u wszystkich 3 | parity — brak ticketu |
| recycler per-share, snapshoty per-share | mamy u Synology/QNAP | częściowo (#2) — pozostaje w raporcie, bez osobnego ticketu (bliska future-work, nie twardy „brak") |
| planowane testy S.M.A.R.T. + historia | mamy u Synology/QNAP | częściowo (#9) — j.w. |

Twarde luki „brak" (2): NFS → #355, iSCSI → #354. Limit z AC (max 8) zachowany, duplikatów
w otwartym backlog nie ma (stan na 2026-12-23: jedynymi otwartymi ticketami pracy są #331, #351,
#354, #355; #38/#343 to open-source/release, nietknięte przez ten audyt).

## Powiązane dokumenty

- `docs/parity-matrix.md` — mapa Android ⇄ web (druga oś „parity": klient ↔ serwer)
- `docs/backup.md`, `docs/ops.md`, `docs/packages.md`, `docs/docker-manager.md`, `docs/vpn.md`