# Changelog

All notable, user-visible changes to EthOS NAS are documented here.

- Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
- Versioning: [SemVer](https://semver.org/) — one version is one `APP_VERSION` in
  `backend/config.py`, one git tag `v<APP_VERSION>` and one entry in the signed
  `releases/index.json`.
- The release ritual (bump → changelog → publish → tag) is mandatory for every push
  of runtime changes: skill `release-tag-changelog`.

## [Unreleased]

## [2.113.64] - 2027-01-02

### Changed

- fix(ui): replace hardcoded #ef4444 and inline styles in states.js (#988)

## [2.113.63] - 2027-01-02

### Changed

- chore(#987): commit leftover ticket changes
- fix(ui): raise phone touch targets to ≥44 px (#987)

## [2.113.62] - 2027-01-02

### Changed

- chore(#986): commit leftover ticket changes
- refactor(app): compress login toggle handler to keep app.js slim (#986)
- fix(ui): replace login emoji with uiIcon glyphs and improve accessibility (#986)

## [2.113.61] - 2027-01-02

### Changed

- chore(#986): commit leftover ticket changes
- refactor(app): compress login toggle handler to keep app.js slim (#986)
- fix(ui): replace login emoji with uiIcon glyphs and improve accessibility (#986)

## [2.113.60] - 2027-01-02

### Changed

- chore(#985): commit leftover ticket changes
- fix(services): add in-flight guard for service actions (#985)

## [2.113.59] - 2027-01-02

### Changed

- fix(overview): return 77 for test skip paths (#984)
- chore(#984): commit leftover ticket changes
- fix(overview): use modal confirm and resetLayout for dashboard reset (#984)

## [2.113.58] - 2027-01-02

### Changed

- chore(#983): commit leftover ticket changes
- fix(overview): replace native alert with modal for configure dashboard (#983)

## [2.113.57] - 2027-01-02

### Changed

- chore(#1165): commit leftover ticket changes
- fix(state): make sidecar checksum atomic and avoid quarantine on mismatch (#1165)

## [2.113.56] - 2027-01-02

### Changed

- chore(#1164): commit leftover ticket changes
- fix(s2s-vpn): add admin guard, local QR, disable verification (#1164)

## [2.113.55] - 2027-01-02

### Changed

- chore(#1163): commit leftover ticket changes
- fix(gallery): add PIN throttling and admin requirement (#1163)

## [2.113.54] - 2027-01-02

### Changed

- chore(#1162): commit leftover ticket changes
- fix(sync): atomic upload with .part, non-blocking writes, size/free checks (#1162)

## [2.113.53] - 2027-01-02

### Changed

- chore(#1161): commit leftover ticket changes
- fix(backup): enforce server-signed bundles with sha256 verification (#1161)

## [2.113.52] - 2027-01-02

### Changed

- fix(sync-client): update parity matrix for pairing/rotate endpoint (#1159)
- chore(#1159): commit leftover ticket changes
- fix(sync-client): require admin, remove hardcoded pairing code and demo side effect (#1159)

## [2.113.51] - 2027-01-02

### Fixed

- Core update helper interprets helper source permissions as octal and rolls back on refusal instead of leaving a new checkout checked out without a restart; a checkout already on the target release now restarts the service when the running process started before it, fixing the contradictory “Update available” / “Already up to date” state (#1271).
- Settings → System now presents the persisted helper outcome as a last-update result and warns when the helper reports the target release installed while the running server is still an older build (#1271).

## [2.113.50] - 2027-01-02

### Changed

- fix(auth): enforce WebAuthn verification and policy require (#1160)

## [2.113.49] - 2027-01-02

### Changed

- fix(ws-auth): add static close code comment for surveillance_ws (#1158)
- fix(ws-auth): enforce account/session checks on WebSocket handlers (#1158)

## [2.113.48] - 2027-01-02

### Changed

- chore(#1155): commit leftover ticket changes
- fix(tests): skip ws cookie auth test on ETHOS_TEST_BASE (#1155)
- fix(tests): return 77 on skipped websocket auth test (#1155)
- chore(#1155): commit leftover ticket changes
- test(ws): add regression test for cookie auth fallback
- fix(ws): use AUTH_COOKIE for surveillance WS cookie fallback
- fix(ws): use AUTH_COOKIE for notifications WS cookie fallback

## [2.113.47] - 2027-01-02

### Changed

- fix(ci): ignore non-HTTP env.get defaults in test-portability TP004

## [2.113.46] - 2027-01-02

### Changed

- fix(security): restrict ethos-usb-partition wrapper to whitelisted commands (#1157)

## [2.113.45] - 2027-01-02

### Fixed

- Core updates no longer roll back with `system provisioning failed` on existing installs: `extra_units` moved out of `deploy/provision.json` into the optional `deploy/extra-units.json` (ignored by older helpers), `ethos-update` stages the signed provision helper before invoking it, and `ethos-usb-baseline` invokes the freshly installed helper so older updaters apply extra systemd units too. Unblocks the v2.113.43/v2.113.44 update path.

### Changed

- CI: raise the pyright Node heap (`NODE_OPTIONS=--max-old-space-size=3072`) and size CI job containers to 4 GB / 2 CPU to stop `fast` job OOM failures.

## [2.113.44] - 2027-01-02

### Changed

- chore(#1156): commit leftover ticket changes
- fix(issue-1156): zip-slip protection and source_path scope sanitization for gallery import

## [2.113.43] - 2027-01-02

### Added

- Storage: USB disks auto-mount at boot and on hot-plug (NAS-style) with stable `/mnt/<name>` paths; fstab entries use `defaults,nofail,x-systemd.automount,x-systemd.device-timeout=10s` so an absent disk leaves an autofs placeholder instead of exposing the root filesystem.
- Storage: mount-point directories are secured as `root:root 0555`; `/etc/fstab` gets a one-time recovery copy; volume registry v2 remembers label, filesystem, last-seen and status.
- Storage UI/API: **Eject** (sync + unmount + `ejected` until replug/manual Mount), **Forget** volume (even when disconnected), missing/absent volume list, and PL/EN messages.
- Storage guard blocks reads/writes under managed USB mount points when the real volume is not mounted or a different disk is mounted (`volume_unmounted` / `volume_mismatch`, HTTP 409).
- Backup preflight records a readable `skipped` when the target disk is disconnected, creates no folders on the root filesystem, keeps the schedule enabled, and emits one deduplicated warning per schedule/state.

## [2.113.42] - 2027-01-02

### Added

- i18n foundations: English/Polish locale runtime with fallback, pluralization and offline caching; language selector in Settings → Language; translated login, first-run wizard, desktop shell, app drawer, command palette, Settings and Package Center metadata.
- Native package windows now receive localized catalogs through `ctx.t`, `ctx.tp`, `ctx.locale` and `ctx.locales`; package manifests can carry `i18n.metadata` and `i18n.catalogs`.
- CI guard `scripts/check_i18n.py` and package i18n contract guard keep en/pl catalogs in sync and block new hardcoded UI strings.

### Changed

- `scripts/ethos-pack` and the package schema validate `i18n` metadata/catalog declarations and include them in the signed catalog index.

## [2.113.41] - 2027-01-02

### Changed

- chore(#1223): commit leftover ticket changes
- fix(desktop): remove ghost cells after package uninstall (#1223)

## [2.113.40] - 2027-01-02

### Changed

- chore(#1154): commit leftover ticket changes
- fix(ws-stats): use query_params.get for token parsing (#1154)

## [2.113.39] - 2027-01-02

### Changed

- chore(#1152): commit leftover ticket changes
- fix(setup): replace placeholder test with real behavioral tests (#1152)
- chore(#1152): commit leftover ticket changes
- fix(setup): require admin and validate wizard-step payload (#1152)

## [2.113.38] - 2027-01-02

### Changed

- chore(#1153): commit leftover ticket changes
- fix(cert): use json_store for atomic state persistence (#1153)

## [2.113.37] - 2027-01-02

### Changed

- chore(#1151): commit leftover ticket changes
- test(pwa): improve waitUntil regression test (#1151)
- fix(pwa): wrap cache.put in event.waitUntil with catch (#1151)

## [2.113.36] - 2027-01-02

### Changed

- chore(#1150): commit leftover ticket changes
- fix(notifications): require admin for package_id notifications (#1150)

## [2.113.35] - 2027-01-02

### Changed

- chore(#1149): commit leftover ticket changes
- fix(issue-1149): add user-preferences i18n endpoint (#1149)

## [2.113.34] - 2027-01-02

### Changed

- chore(#1148): commit leftover ticket changes
- fix(frontend): endpoint_backup XSS via innerHTML and raw fetch (#1148)

## [2.113.33] - 2027-01-02

### Changed

- chore(#1146): commit leftover ticket changes
- fix(share): replace placeholder test with real behavioral test (#1146)
- chore(#1146): commit leftover ticket changes
- fix(share): move file I/O to thread and add size limit test (#1146)

## [2.113.32] - 2027-01-02

### Changed

- chore(#1140): commit leftover ticket changes
- test(downloads): add SSRF regression test for nzb_queue (#1140)
- chore(#1140): commit leftover ticket changes
- test(downloads): add real behavioral SSRF and size limit tests for nzb_queue (#1140)
- fix(downloads): enforce http/https for NZB URL (#1140)
- fix(downloads): validate nzb_url and limit size (#1140)

## [2.113.31] - 2027-01-02

### Changed

- fix(state): update test_future_version_is_never_overwritten to expect no overwrite (#1144)
- chore(#1144): commit leftover ticket changes
- fix(state): reset downgrade flag on load and guard writes (#1144)
- fix(state): prevent direct save overwrite on downgrade (#1144)
- chore(#1144): commit leftover ticket changes
- fix(state): prevent downgrade overwrite in json_store (#1144) - add real behavioral test
- chore(#1144): commit leftover ticket changes
- fix(state): prevent downgrade overwrite in json_store (#1144)

## [2.113.30] - 2027-01-02

### Changed

- chore(#1147): commit leftover ticket changes
- fix(appearance): stream wallpaper upload with size limit (#1147)

## [2.113.29] - 2027-01-02

### Changed

- chore(#1145): commit leftover ticket changes
- fix(auth): verify JWT before skipping rate limit (#1145)

## [2.113.28] - 2027-01-02

### Changed

- chore(#1143): commit leftover ticket changes
- fix(share): add rate limit and min password length for public share links (#1143)

## [2.113.27] - 2027-01-02

### Changed

- chore(#1142): commit leftover ticket changes
- fix(issue-1142): create secret files with 0600 from start (#1142)

## [2.113.26] - 2027-01-02

### Changed

- chore(#1141): commit leftover ticket changes
- fix(packages): replace 0o777 fallback with safe 0o750 and add regression test (#1141)

## [2.113.25] - 2027-01-02

### Changed

- chore(#1139): commit leftover ticket changes
- fix(frontend): clear in-memory token on logout (#1139)

## [2.113.24] - 2027-01-02

### Changed

- chore(#1137): commit leftover ticket changes
- fix(backup): delete_peer persists removal (#1137)

## [2.113.23] - 2027-01-02

### Changed

- chore(#1136): commit leftover ticket changes
- fix(issue-1136): remove unused import
- fix(issue-1136): use registry role for auth checks

## [2.113.22] - 2027-01-02

### Changed

- chore(#1135): commit leftover ticket changes
- fix(auth): require admin for health report endpoints (#1135)

## [2.113.21] - 2027-01-02

### Changed

- chore(#1135): commit leftover ticket changes
- fix(auth): require admin for health report endpoints (#1135)

## [2.113.20] - 2027-01-02

### Changed

- chore(#1134): commit leftover ticket changes
- test(user_isolation): update expectations for admin-only gallery/video config (#1134)
- fix(auth): require admin for gallery/video config endpoints (#1134)

## [2.113.19] - 2027-01-02

### Changed

- chore(#1133): commit leftover ticket changes
- fix(security): remove duplicate /security/advisor prefix (#1133)

## [2.113.18] - 2027-01-02

### Changed

- chore(#1132): commit leftover ticket changes
- fix(certificates): remove duplicate /api/certificates prefix (#1132)

## [2.113.17] - 2027-01-02

### Changed

- chore(#1131): commit leftover ticket changes
- fix(share): SSRF protection for URL downloads (#1131)

## [2.113.16] - 2027-01-02

### Changed

- chore(#1130): commit leftover ticket changes
- fix(share): annotate silent OSError cleanup (#1130)
- fix(share): path traversal sanitization and atomic write (#1130)

## [2.113.15] - 2027-01-02

### Changed

- chore(#1129): commit leftover ticket changes
- fix(cloud-sync): restrict API to admin only (#1129)

## [2.113.14] - 2027-01-01

### Changed

- chore(#1128): commit leftover ticket changes
- fix(auth): correct logout cookie path typo (#1128)

## [2.113.13] - 2027-01-01

### Changed

- chore(#1127): commit leftover ticket changes
- fix(snmp): require admin role for all SNMP endpoints (#1127)

## [2.113.12] - 2027-01-01

### Changed

- chore(#982): commit leftover ticket changes
- test(fim): add behavioral UI test for showConfirm/emptyState (#982)
- fix(fim): add logger imports to satisfy frontend catch logging guard (#982)
- fix(fim): replace native confirm with showConfirm, add states and notify (#982)

## [2.113.11] - 2027-01-01

### Changed

- chore(#981): commit leftover ticket changes
- fix(ui): add missing icons globe/power/key/cloud and replace files with folder (#981)

## [2.113.10] - 2027-01-01

### Changed

- fix(files): atomic unique dest reservation cleanup (#1172)
- chore(#1172): commit leftover ticket changes
- test(files): improve unique_dest race test with content verification (#1172)
- fix(files): atomic unique dest reservation (#1172)

## [2.113.9] - 2027-01-01

### Changed

- fix(test): make sortable headers a11y test portable (#980)
- chore(#980): commit leftover ticket changes
- fix(a11y): make sortable table headers keyboard focusable (#980)

## [2.113.8] - 2027-01-01

### Changed

- fix(files): skip symlinks recursively in copy/move (#1173)
- fix(files): annotate intentional symlink cleanup OSError (#1173)
- fix(files): add copy worker symlink skip test (#1173)
- chore(#1173): commit leftover ticket changes
- fix(files): block symlink escape in zip, copy and CLI extract (#1173)

## [2.113.7] - 2027-01-01

### Changed

- fix(files): annotate silent pass and restore pi-lens suppressions (#1171)
- fix(file_ops): remove unrelated pi-lens/pyright comments (#1171)
- chore(#1171): commit leftover ticket changes
- test(files): replace placeholder with behavioral chunked upload guard tests (#1171)
- chore(#1171): commit leftover ticket changes
- fix(files): enforce chunked upload size budget and free space (#1171)
- fix(files): enforce chunked upload budget and free space (#1171)

## [2.113.6] - 2027-01-01

### Changed

- chore(#978): commit leftover ticket changes
- test(files): replace placeholder with Playwright a11y regression test (#978)
- chore(#978): commit leftover ticket changes
- fix(files): add aria-label and aria-pressed to Files toolbar buttons (#978)

## [2.113.5] - 2027-01-01

### Changed

- chore(#979): commit leftover ticket changes
- fix(logs): add aria-pressed and aria-current for a11y (#979)

## [2.113.4] - 2027-01-01

### Changed

- fix(a11y): restore focus and trap Tab in command palette (#977)

## [2.113.3] - 2027-01-01

### Changed

- fix(network): a11y labels, canvas aria, inline styles removal, WoL retry+colspan (#952)

## [2.113.2] - 2027-01-01

### Changed

- chore(#976): commit leftover ticket changes
- fix(audit): use is-bad/is-warn/is-info for action tags (#976)

## [2.113.1] - 2027-01-01

### Changed

- fix(a11y): App Drawer dialog semantics, focus trap and accessible name (#975)

## [2.113.0] - 2027-01-01

### Changed

- chore(#954): commit leftover ticket changes
- feat(network): classify interfaces, hide virtual, sort physical first (#954)

## [2.112.0] - 2027-01-01

### Changed

- fix(network): ensure connectivity card renders on first load after tab switch (#953)
- test(network): add connectivity cache regression test (#953)
- feat(network): optimize polling with connectivity cache and partial re-render (#953)

## [2.111.0] - 2027-01-01

### Changed

- fix(ci): raise network.js size budget for sections rail (#951)
- feat(network): split Network app into 5 sections with rail (#951)

## [2.110.0] - 2027-01-01

### Changed

- fix(network): raise frontend size budget for network.js to accommodate top talkers panel (#958)
- chore(#958): commit leftover ticket changes
- feat(network): add top talkers panel with 1h/24h/7d windows and raise minutes limit to 10080 (#958)

## [2.109.0] - 2027-01-01

### Changed

- fix(network): raise frontend size budget for network.js QoS UI (#957)
- chore(#957): commit leftover ticket changes
- feat(network): add QoS bandwidth limits per interface (#957)

## [2.108.6] - 2027-01-01

### Changed

- chore(#948): commit leftover ticket changes
- fix(network): improve shell injection test with monkeypatch (#948)
- chore(#948): commit leftover ticket changes
- fix(network): remove shell injection, add validation, atomic writes, 409 for duplicates (#948)

## [2.108.5] - 2027-01-01

### Changed

- chore(#950): commit leftover ticket changes
- test(network): add regression tests for bonds/vlans/routes UI (#950)
- fix(network): add bond/vlan/route UI with modals, delete, error retry (#950)

## [2.108.4] - 2027-01-01

### Changed

- chore(#943): commit leftover ticket changes
- fix(docker): propagate 503 for unreachable daemon in pull/prune/volume endpoints (#943)

## [2.108.3] - 2027-01-01

### Changed

- chore(#949): commit leftover ticket changes
- fix(network): prevent WoL API call for non-admin (#949)

## [2.108.2] - 2027-01-01

### Changed

- chore(#947): commit leftover ticket changes
- fix(power): add weekly_plan and exceptions to PowerEntryRequest (#947)

## [2.108.1] - 2027-01-01

### Changed

- chore(#942): commit leftover ticket changes
- fix(compose): combine stdout+stderr in run_project_action output (#942)

## [2.108.0] - 2027-01-01

### Changed

- chore(#945): commit leftover ticket changes
- feat(docker): add networks API endpoints (#945)

## [2.107.0] - 2027-01-01

### Changed

- chore(#944): commit leftover ticket changes
- feat(docker): add GET /api/docker/stats endpoint (#944)

## [2.106.0] - 2027-01-01

### Changed

- chore(#955): commit leftover ticket changes
- feat(network): systemd-networkd IPv4/DNS/gateway/MTU config with rollback (#955)

## [2.105.0] - 2027-01-01

### Changed

- fix(ui): replace ad-hoc font-size with token for carousel button (#940)
- chore(#940): commit leftover ticket changes
- feat(packages): add freshness metadata and carousel (#940)

## [2.104.0] - 2027-01-01

### Changed

- chore(#663): commit leftover ticket changes
- test(shares): add real behavioral tests for vfs_fruit default (#663)
- test(shares): replace placeholder test with real behavioral test for vfs_fruit default (#663)
- chore(#663): commit leftover ticket changes
- test(shares): add regression test for default fruit enabled (#663)
- chore(#663): commit leftover ticket changes
- feat(shares): enable vfs_fruit by default for Time Machine support (#663)
- chore(#797): commit leftover ticket changes

## [2.103.0] - 2027-01-01

### Changed

- chore(#918): commit leftover ticket changes
- feat(usb): auto-provision XFS/BTRFS baseline packages (#918)

## [2.102.2] - 2027-01-01

### Changed

- fix(test): update remote access wizard UI test to expect card removed per QA #636
- fix(network): remove remote access card from Network app to match QA #636 order

## [2.102.1] - 2027-01-01

### Changed

- chore(#920): commit leftover ticket changes
- fix(editor-ssh): replace smart quote in list_projects command and add regression test (#920)

## [2.102.0] - 2026-12-31

### Changed

- chore(#672): commit leftover ticket changes
- feat(backup): add VM verify support and improve tests (#672)
- chore(#671): commit leftover ticket changes
- feat(config): add behavioral tests for disaster recovery bundle (#671)
- chore(#665): commit leftover ticket changes
- feat(backup): add behavioral tests for rclone crypt creator with escrow (#665)
- chore(#701): commit leftover ticket changes
- feat(s2s-vpn): add real behavioral tests for site-to-site VPN wizard #701

## [2.101.0] - 2026-12-31

### Changed

- feat(remote-access): replace placeholder UI test with real behavioral test (#696)
- chore(#696): commit leftover ticket changes
- fix(test): relax loading placeholder check for flaky UI test (#696)
- feat(remote-access): add UI presence test for wizard card (#696)
- feat(remote-access): restore Remote Access Wizard UI card (#696)
- chore(#685): commit leftover ticket changes
- feat(gallery): add behavioral tests for auto-albums #685

## [2.100.0] - 2026-12-31

### Changed

- chore(#690): commit leftover ticket changes
- feat(podcast): replace placeholder test with real behavioral test (#690)
- chore(#690): commit leftover ticket changes
- feat(podcast): add behavioral test for episode view/download/OPML (#690)
- feat(podcast): add episode list view with download/stream and status UI (#690)
- chore(#706): commit leftover ticket changes
- feat(cert): add behavioral pytest tests for unified certificate manager (#706)

## [2.99.0] - 2026-12-31

### Changed

- feat(auth): improve webauthn tests to use real token minting (#703)
- chore(#703): commit leftover ticket changes
- feat(auth): fix webauthn credential storage and add tests (#703)

## [2.98.0] - 2026-12-31

### Changed

- feat(sftp): add key rotation UI for #676
- chore(#673): commit leftover ticket changes
- feat(drive): add real behavioral tests for #673

## [2.97.9] - 2026-12-31

### Changed

- fix(issue-898): improve notifications_service emit_event dummy return
- fix(issue-898): pyright type fixes for test files (63 errors)

## [2.97.8] - 2026-12-31

### Changed

- chore(#899): commit leftover ticket changes
- fix(tests): pyright type fixes for 10 test files (issue #899) — revert backend breaking changes, keep pyright ignores
- chore(#899): commit leftover ticket changes
- fix(tests): pyright type fixes for 10 test files (issue #899)
- chore(#897): commit leftover ticket changes
- fix(tests): add type hints to api helper to resolve pyright errors (#897)

## [2.97.7] - 2026-12-31

### Changed

- chore(#900): commit leftover ticket changes
- fix(tests): pyright type fixes for 27 test files (issue #900)

## [2.97.6] - 2026-12-31

### Changed

- fix(services): pyright type fixes for USB/Docker/image/shares (issue #894)

## [2.97.5] - 2026-12-31

### Changed

- fix(routers): pyright type fixes for access_control, system_os_image, video_station, editor_ssh (#893)
- ci(release): verify historical signed-index entry and drop duplicate suite (#915)
- test(release): guard historical index entry match (#915)
- ci(release): verify historical signed-index entry and drop duplicate suite (#915)

## [2.97.4] - 2026-12-31

### Changed

- chore(#896): commit leftover ticket changes
- fix(services): pyright type fixes for push, nfs, password_policy, tmdb, build_podcast_catalog (#896)

## [2.97.3] - 2026-12-31

### Changed

- fix(services): pyright type fixes for issue #895

## [2.97.2] - 2026-12-31

### Changed

- fix(storage): give RAID replace selects accessible names (#661 regression)

## [2.97.1] - 2026-12-31

### Fixed

- **Settings → System: OS package update and Repair packages no longer fail with `Read-only file system`** — the systemd unit no longer masks `/usr/lib/modules`, so `ethos-os-update` (and other apt helpers) can install and repair kernel packages again (#912)

## [2.97.0] - 2026-12-31

### Changed

- feat(storage): add Disk Power UI for spin-down settings #659
- chore(#656): commit leftover ticket changes
- fix(zfs): correct pool stats parser and update tests (#656)
- feat(storage): add ZFS deep management tests (#656)
- chore(#661): commit leftover ticket changes
- feat(storage): add real automated tests for RAID drive replacement (#661)
- fix(storage): restore RAID drive replacement wizard UI (#661)
- chore(#655): commit leftover ticket changes

## [2.96.0] - 2026-12-31

### Added

- **Settings → System: one-click Ubuntu package repair** — when an interrupted upgrade leaves unfinished dpkg/apt dependencies, the card now explains the problem and offers **Repair packages** (or a failing check repairs the safe state automatically once); repair runs `dpkg --configure -a` and `apt-get --no-remove -f install`, never removes packages, and stops with a clear list if a removal would be required (#908, 4688571)

### Fixed

- Music: ReplayGain storage uses the shared JSON store API instead of broken calls (509110b)
- Provisioning: `openssh-client` host-requirement sudoers rules are now shipped through `deploy/provision.json` (4688571)
- Tests: gapless endpoint checks now run on the QA VM (784f010)

## [2.95.1] - 2026-12-31

### Fixed

- Terminal: tmux alternate-screen sequences are stripped and pane history is injected on attach so scrollback works on touch and desktop (#740, 3010c7b)
- Downloads: torrent validation checks the first block and parses incrementally, keeping valid large torrents accepted while avoiding reading huge fake files (#801, 2feecc5)
- Terminal PWA: scrub-anchor arrow tests now match real escape sequences (#738, 8ee1f81)

## [2.95.0] - 2026-12-31

### Changed

- fix(types): clear two baseline pyright errors and lower the ratchet baseline (epic #901)
- feat(pack): ethos-pack auto — one-command catalog publish + orchestrator sweep (#906)
- ci(release): skip the GitHub tag push when the tag is already mirrored (#903)

## [2.94.1] - 2026-12-31

### Changed

- fix(release): read commit_sha/status from the Forgejo run detail in ci_status (#903)
- docs(changelog): drop the duplicate [Unreleased] heading left by the first auto release (#903)
- fix(release): auto release refuses shallow clones and duplicate [Unreleased] headings (#903)

## [2.94.0] - 2026-12-31

### Changed

- Automated release ritual: `scripts/ethos-release auto` bumps `APP_VERSION`,
  promotes the CHANGELOG section, publishes the signed index and tags the code sha
  in one command; `release.yml` now refuses a tag that is not the published
  release in the signed index (#903)

## [2.93.17] - 2026-12-31

### Changed

- **CI: pyright is a regression gate** — the type-check step no longer hides errors behind
  `continue-on-error`: `scripts/pyright_gate.py` fails the build when the error count grows above
  a per-area baseline (`pyright-baseline.json`: backend 56, scripts 2, tests 250) and burn-down
  tickets lower it (#892, epic #901).

### Fixed

- **CI: stale runner git-cache locks** — the Forgejo runner container clears leftover
  `shallow.lock` files before starting and shuts down gracefully, so cloned repos no longer fail
  with `Unable to create '.../shallow.lock': File exists`.
- **CI: GitHub mirror** — master commits are pushed to `github.com/SyncHot/ethos-nas` only after
  the fast suite passes; release tags go through the release workflow.

## [2.93.12] - 2026-12-29

### Fixed

- **Podcast app import error** — `podcast.js` no longer imports non-existent `apiPost` from `core/api.js`; uses `apiRequest` instead, fixing Uncaught SyntaxError that broke desktop UI loading.

## [2.93.11] - 2026-12-29

### Fixed

- **Rollback Fleet dashboard** — removed the Fleet dashboard feature introduced in v2.93.10 build 1560 that caused production instability on nas.myserver.pl. The revert restores the pre-fleet code base, ensuring stable operation. Release published with QA VM gate enforced.

## [2.93.16] - 2026-12-30

### Added

- **RSS v2 filters: quality profile + episode matching** — episode regex extraction, quality tag extraction, config normalization with quality_profile/episode_regex/cooldown_minutes, and matches_v2 filtering. (#830)

### Fixed

- **Frontend apiDelete fix** — replace missing apiGet/apiPost/apiPatch/apiDelete with apiRequest in fim.js and watch_rules.js (#870), fixing Uncaught SyntaxError that broke dashboard icon loading.

## [2.93.13] - 2026-12-30

### Added

- **Notifications: ntfy channel with routing, quiet hours and UI** — ntfy alert delivery with topic-based routing, quiet hours, token support, and UI panel with test button. PR #850 merged.

## [2.93.10] - 2026-12-29

### Added

- **Podcast app with subscriptions, OPML import/export, download status** (#690) — new core Podcast app registered in registry and app-icons, mountShell UI for subscriptions, client-side OPML import/export, download status UI. PR #762 merged.

## [2.93.9] - 2026-12-29

### Added

- **App Drawer organization** (#725) — the drawer now groups apps into categories (packages use
  their manifest `category`, core apps a fixed map), pins favourites to a starred top row, allows
  drag-reordering via a grip handle on each tile (order persists per user), and hides unused apps
  in a collapsible Hidden section that can be restored at any time. Everything syncs per account
  and survives sessions and devices.

## [2.93.8] - 2026-12-29

### Added

- **Settings → About: EthOS OS card** (#730) — when the server runs on an EthOS OS image, the About
  page now shows the appliance OS build (version, platform variant/arch, base image, build date);
  on a source checkout it explains that no OS build info is available. The same identity is exposed
  to apps and packages as `capabilities.os` on `/api/system/status`.

## [2.93.7] - 2026-12-29

### Fixed

- **Restart App no longer reloads the page mid-restart** (#751) — clicking Restart in the top-right
  user menu (or the Storage app's restart button) used to reload the page within ~1 s, while the old
  server was still shutting down package services before `os.execv`; the new process then came up
  underneath the freshly loaded page and every API/WebSocket call failed, leaving a broken UI. The
  restart overlay now waits for the server to actually stop — the same mechanism the Reboot flow has
  used — and reloads once the new server answers; a restart that never takes down reports failure
  with a retry button instead of silently reloading. The Update flow is unchanged (it already only
  showed the overlay once the server was down or verified back up).

## [2.93.6] - 2026-12-29

### Changed

- **Terminal PWA: new tabs open straight into a host shell** (#750) — a new tab (and the fallback
  after closing the last one) now targets `host` (`bash --login` as the service account) instead of
  the terminal-native login prompt, so commands like `ssh user@host` work immediately with no
  `login:`/`Password:` step. The in-PTY Linux login stays reachable through the `?target=login` /
  `?target=user:<name>` URL escape hatch.

## [2.93.5] - 2026-12-28

### Changed

- **Terminal PWA: buttons and controls are ~60 % smaller** (#742) — the on-screen keyboard keys,
  menu buttons, tab close/add buttons, suggestion chips and the login form rendered at the old
  44 px touch-target size and dominated the screen; they now render as compact 18 px controls,
  giving the terminal itself much more room. Both themes, no layout regressions.

## [2.93.4] - 2026-12-28

### Fixed

- **Terminal PWA: switching tabs no longer drags a held key along** (#735) — holding an arrow
  (or any repeat key) and tapping another terminal tab used to keep the auto-repeat stream running
  into the newly activated session; the hold now stops on the tab switch, exactly like when the
  app loses focus, and a fresh tap works right away.

## [2.93.3] - 2026-12-28

### Fixed

- **Terminal PWA (mobile): the key-bar layout editor no longer sticks open** (#734) — the
  "Customize key bar" panel was visible from page load on touch devices (its `display:flex`
  beat the `hidden` attribute), so "Done" looked dead, the extra ~280 px block squeezed the
  terminal pane until output could not be scrolled. The panel is now truly hidden until you
  open it, and "Done" restores the full pane height.

## [2.93.2] - 2026-12-28

### Fixed

- **Music: tracks found via search now start almost instantly** (#731) — the first three results
  are stream-resolved in the background right after the results paint, so pressing play uses the
  cached direct-https URL (~1 s to sound) instead of resolving on click. Concurrent resolves of the
  same track (warm-up + playback + proxy retry) now share a single engine extraction, which also
  removes the duplicate YouTube bot-check retries that could stretch playback start to 25–35 s.
  Nothing is downloaded: playback still streams through the same-origin proxy.

## [2.93.1] - 2026-12-28

### Fixed

- **Download Manager: a URL answering with HTML instead of a .torrent no longer ends as a silent
  "completed"** (#603) — when the task name, Content-Type or Content-Disposition signalled a
  torrent but the body was not valid bencode (typically a login page served with a 200), the task
  now finishes as `error` naming the problem ("the server returned HTML instead of a .torrent file
  — the site probably requires login") instead of completing with an HTML file on disk. Valid
  torrents are unaffected; configured mirrors still get their chance before the task is given up.

## [2.93.0] - 2026-12-28

### Fixed

- **Updates card no longer offers the release you just installed** (#612) — after a self-update
  (or a manual git pull / rollback) the cached `update_available` verdict was recomputed only on
  the next TTL expiry or manual check, so `GET /api/system/update` kept returning
  `update_available=true` against the *pre-update* checkout. `reconcile_result()` now re-evaluates
  the verdict against the running checkout at startup (cached `latest` only — no network,
  `checked_at`/TTL/cadence untouched).

## [2.92.0] - 2026-12-28

### Changed

- **Notification Center → off-device delivery settings** (#622, EPIC #613) — the Settings →
  Alerts section (SMTP email, Telegram/Discord webhook, routed event sources, recent
  deliveries) moved into the Notification Center sheet: the gear button in the drawer
  header now fills an admin-only delivery panel (lazy-loaded on open). The Settings app
  no longer has an Alerts section. Backend `notifications.py` untouched. Also hardens
  `test_notifications.py` against concurrent QA-VM backup events and raises the
  index.html line budget 300 → 310 for the new delivery container.

## [2.91.0] - 2026-12-28

### Changed

- **Network app → DDNS + Wake-on-LAN cards** (#621, EPIC #613) — the Settings → Remote section
  (DDNS updater: custom URL / DuckDNS / No-IP / Dynv6, status, recent attempts, check-now) and
  the Wake-on-LAN half of Settings → Power (entries table, add/edit/delete, magic-packet send)
  moved into the core Network app as two cards at the bottom of the page. The Settings → Power
  section is reduced to the auto-shutdown policy only. No backend changes (`/api/ddns/*`,
  `/api/power/entries*` untouched). Settings no longer has a Remote section.

## [2.90.0] - 2026-12-28

### Changed

- **Packages app → Settings tab** (#620, EPIC #613) — the default data folder configuration for
  Docker-backed packages (set/reset folder + “How it works”) moved from Settings into the core
  Packages app as a new “Settings” tab. No backend changes (`/api/packages/settings` untouched);
  `tests/test_package_settings.py` needed no adaptation (it covers the backend schema only).
  Settings no longer has a Packages section.

## [2.89.0] - 2026-12-28

### Changed

- **Settings → one “System & updates” section** (#619, EPIC #613) — the Updates (EthOS core
  release, Android APKs, Music/Books/Terminal PWA links) and System (Ubuntu package updates,
  EthOS OS image A/B install, reboot-required card) sections merged into a single surface with
  readable groups. No backend changes (`/api/system/*`, `/api/app/*` untouched); restart/shutdown
  stay in the Storage app’s Maintenance danger zone (#618). Settings no longer has separate
  Updates/System entries.

## [2.88.0] - 2026-12-28

### Changed

- **Storage app → Maintenance tab** (#618, EPIC #613) — the Settings → Maintenance section
  (caches & recycle bin with “Clean now”, trash-retention policy and the danger zone with
  restart/reboot) now lives in the core Storage app as a new “Maintenance” tab. Health
  thresholds already moved to Overview (#617); the vestigial health fetch in the old section
  is gone. No backend changes (`/api/system/retention/*`, `/api/system/restart`,
  `/api/system/shutdown` untouched). Settings no longer has a Maintenance entry.

## [2.87.0] - 2026-12-28

### Changed

- **Overview app → Health monitor panel** (#617, EPIC #613) — the Settings → Health section
  (status, check rows, “Run check now”) and the health threshold config (moved out of
  Settings → Maintenance) now live in the core Overview app. One home for health; no backend
  changes (`/api/health/*` untouched). Settings no longer has a Health entry.

## [2.86.0] - 2026-12-28

### Changed

- **Security app → Login guard tab** (#629, umbrella #616 complete) — the Settings →
  Sign-in section (brute-force config, trusted-IP allowlist, blocked addresses with
  manual unlock) moved into the core Security app as a new “Login guard” tab. No backend
  changes; `/api/security/login-guard` untouched. Settings no longer has a Sign-in entry.

## [2.85.0] - 2026-12-28

### Changed

- **Security app → Account tab** (#628, EPIC #613) — the Settings → Security section
  (session info, API keys, TOTP/2FA enrollment + recovery codes, active sessions)
  moved into the core Security app as a new “Account” tab. No backend changes;
  `/api/auth/*` untouched. Settings → Sign-in (login guard) stays until #629.

### Fixed

- Frontend size-budget guard: raised budgets for `packages.js` (#605), `storage.js`
  (snapshots) and `terminal.js` (#594–#597) — the guard was red on HEAD; raises are
  deliberate per the test’s policy.

## [2.84.0] - 2026-12-28

### Removed

- Settings: **Tasks section removed** (#615, EPIC #613) — scheduled backups and
  cron jobs now have one home: the core **Cron Jobs** app (Enable/Disable
  toggles included). The `/api/tasks` registry backend stays for the backup
  scheduler.

### Fixed

- Tests: `test_app_ui` no longer expects the removed Sharing section (#614
  leftover).

## [2.83.0] - 2026-12-28

### Added

- Terminal PWA: **gesture layer** (#595) — long-press + drag on an arrow steers
  the auto-repeat stream onto adjacent arrows (continuous, no restart delay;
  #594 stop paths unchanged), and a double-tap on the key-bar background
  (never a key) inserts Tab. Keys keep single-tap semantics; the phantom-click
  guard is untouched.

## [2.82.0] - 2026-12-28

### Added

- Terminal PWA: **customizable key bar** — ⋯ menu → "Customize key bar" opens a
  layout editor to reorder/hide the four key groups (modifiers+basics, arrows,
  navigation, special characters); changes persist client-side (localStorage),
  survive reloads and tab switches, fall back to defaults when the stored value
  is corrupt, and Reset restores the historic layout (ethos-nas#597).

## [2.81.0] - 2026-12-28

### Added

- Terminal PWA: the mobile key bar gains a **special-characters row** — `/ | ~ - _ .`
  for paths and flags without opening the soft keyboard; an armed sticky Ctrl/Alt
  remaps them exactly like soft-keyboard characters (Ctrl+`_` → `\x1f`, Alt+`/` →
  `\x1b/`) (ethos-nas#596).

### Removed

- Settings: **Sharing** section — a duplicate stub; the Sharing app is the single
  home for share grants (#614).

## [2.80.0] - 2026-12-28

### Added

- Package Center: new **Browser apps** tab — download-only browser extension
  packages (first: EthOS Downloader for Chrome) with sha256 and load-unpacked
  instructions instead of an Install button (#605).
- Package manifests can declare a `browser` block (`target`, `artifact`); the
  signed catalog index carries resolved download URLs (#605).

### Removed

- Settings: **Browser extension** card and the `/api/app/*?app=extension`
  endpoints — browser extensions are now distributed exclusively through
  Package Center's Browser apps tab (#606).

## [2.79.1] - 2026-12-28
### Fixed
- Download manager: `.torrent` uploads no longer reject files that are merely
  wrapped — UTF-8 BOM, leading whitespace and gzip-compressed torrents now parse;
  genuinely bad files get an actionable reason (HTML/login page, plain text,
  corrupt bytes) instead of a bare "not a torrent file" (ethos-nas#600).

## [2.79.0] - 2026-12-28
### Added
- Terminal PWA: the mobile key bar gains an `Fn` toggle that swaps the arrow/nav rows for three function-key pages (F1–F4, F5–F8, F9–F12) sending standard xterm sequences — tapping a key returns to the normal page; hold-repeat speed is now a menu setting (Slow / Normal / Fast, default unchanged) and an optional haptic tick can vibrate on Ctrl/Alt taps (off by default, only where the device supports it) (ethos-nas#598).

## [2.78.1] - 2026-12-28
### Fixed
- Terminal PWA: holding an arrow on the mobile key bar now stops auto-repeat when a finger slides off the key — touch pointer capture previously hid that gesture until release, so repeats ran on until the key was lifted — and when the app loses focus. Expanded E2E coverage for the key bar (sticky modifiers, repeat-stop paths, Ctrl+C/SIGINT, desktop/mobile visibility) (ethos-nas#594).

## [2.78.0] - 2026-12-28
### Added
- Terminal PWA: mobile key bar above the Android keyboard — three groups of four keys
  (Ctrl, Alt, Esc, Tab · ← ↑ ↓ → · Home, End, PgUp, PgDn). Arrows repeat while held;
  sticky Ctrl/Alt turn the next typed letter into its control/meta key (Ctrl+C, Ctrl+L,
  Alt+b …) and Ctrl+←/→ jump by word; PgUp/PgDn drive pagers (ethos-nas#591, #593).

## [2.77.7] - 2026-12-28
### Fixed
- API rate limiting disabled for authenticated users

## [2.77.6] - 2026-12-28
### Fixed
- Photos: private media endpoints now read `ps` token and JWT from header/cookie instead of query string, preventing token leakage in logs/referrer (ethos-nas#585).

## [2.77.5] - 2026-12-27
### Fixed
- Backup packages: atomic JSON writes (temp+fsync+rename) for `record.json`/`_core.json` to avoid partial files on power loss or full disk (ethos-nas#571).

## [2.77.4] - 2026-12-27
### Added
- Backup remote: post-sync rclone integrity verification with checksum check after sync (ethos-nas#572).

## [2.77.3] - 2026-12-27
### Added
- Store: checksum (sha256) validation for JSON stores to detect silent corruption, with quarantine on mismatch and sidecar bootstrap (ethos-nas#573).

## [2.77.2] - 2026-12-27
### Added
- Central rate limiting for `/api/*` (100 req/min per IP) and brute-force protection for `/api/auth/login` (audit #555, ethos-nas#568).

## [2.77.1] - 2026-12-26
### Added

- Editor SSH: backend manager for local port forwards — create/list/start/stop forwards per saved host, with persistence in `editor_ssh_forwards.json` and reap of stale PIDs (ethos-nas#529).

### Fixed

- Editor SSH: enforce forward ownership on stop endpoint to prevent stopping unrelated forwards (ethos-nas#530).

## [2.77.0] - 2026-12-26
### Added

- Code Editor: the bottom terminal panel can now target a saved SSH host — pick one from the target menu («SSH hosts» group, `user@host` labels), type on the remote machine through a real PTY (`ssh -tt`, key or password auth, secrets never in argv), resize with the pane, and see readable disconnect/exit states; per-user session cap (4) with a clear «too many SSH sessions» notice, 16 global (ethos-nas#314, ethos-packages#314).

## [2.76.0] - 2026-12-26
### Added

- Code Editor (backend): remote SSH host manager — add/list/update/delete hosts with credentials encrypted at rest (AES-256-GCM), a readable «Test połączenia» (server banner/version, clear errors for refused/timeout/auth failures) and read-only project-directory listing with markers (.git, package.json, pyproject.toml, ethos-nas) (ethos-nas#525).

## [2.75.4] - 2026-12-26
### Fixed

- Files: downloading a multi-item selection as ZIP keeps every selected item, and Ctrl/Cmd+click in the search results now selects rows (plain click still opens the containing folder), so search matches outside the current directory can be zipped like any other selection (ethos-nas#523).

## [2.75.3] - 2026-12-26
### Fixed

- Packages: installing over a stale, root-owned package directory no longer fails forever — leftover containers that still bind-mount inside the directory are stopped before the reclaim, the rename error is logged instead of swallowed, and if reclaim still fails the message names the exact containers to stop (ethos-nas#519).

## [2.75.2] - 2026-12-26
### Security

- Setup: a successful first-run claim now removes the image's plaintext first-boot credential file (`/etc/ethos-os/firstboot-credentials.txt`) — its password is dead after the claim, and leaving it on disk only exposed the path (ethos-os-release#71, ethos-nas#518).

## [2.75.1] - 2026-12-26
### Fixed

- Storage: creating a point-in-time snapshot of a share the EthOS service user cannot write to now returns a clean 403 with an actionable message instead of a generic server error (ethos-os-release#59).

## [2.75.0] - 2026-12-26
### Added

- Storage: shared folders can now be protected with point-in-time snapshots — the Shares tab gains a snapshots panel to create, list (size + file count), restore and delete them, plus a cron schedule with per-share and day-based retention. btrfs shares get read-only subvolume snapshots; every other filesystem falls back to hardlink snapshots that survive deletion (ethos-os-release#59).

## [2.74.0] - 2026-12-26
### Added

- Storage: a new admin-only RAID tab lists every mdadm array with its state, size and per-member health (active/faulty/spare tags plus an "Member health" detail view backed by `mdadm --detail`), offers a RAID1 create flow that picks at least two free detected disks (existing array members are excluded) and stops arrays behind a confirmation dialog; long operations report through the shared progress panel and degradation keeps surfacing via the global notification center (#517).

## [2.73.0] - 2026-12-26
### Added

- Storage: RAID1 arrays can now be created, stopped and inspected from the NAS API — admin endpoints behind the `ethos-raid` root helper report per-member health (faulty/removed/spare) and raise a notification when an array degrades (#516).

## [2.72.0] - 2026-12-26
### Added

- Storage: RAID arrays can now be managed from the NAS — a new root helper `ethos-raid` (with an exact, argument-free sudoers rule) creates, stops and inspects RAID1 mdadm arrays with strict device-path validation; the management UI and API land in follow-up tickets (#515).

## [2.71.0] - 2026-12-26
### Added

- Storage: the Shares tab now has a per-folder WebDAV toggle — enable or disable WebDAV access for any shared folder straight from the table (Enable/Disable button, "on" tag with the `/dav/<share>` mount path); success and errors are reported through the notification center and the view refreshes after every change (#514).

## [2.70.0] - 2026-12-26
### Added

- WebDAV: shares can now be exposed over WebDAV — an admin enables a directory under Shares → WebDAV API (`/api/shares/webdav`), and any EthOS account mounts it at `/dav/<share>` from Finder/Explorer/DaviX5/curl with its usual username and password (HTTP Basic → PAM). Browsing, upload, download, delete, create-folder, copy and move work; disabled shares stay invisible (404), every path is scope-checked against the account's own permissions, and brute-force logins are rate-limited (#513).

## [2.69.1] - 2026-12-26
### Fixed

- Downloads: transfer-level retries are now visible — a task whose host is unreachable shows the current retry attempt ("retrying connection n/10") and last error through the tasks API instead of a frozen "Downloading · 0%" row; a dead host (connection refused / DNS failure at zero bytes) fails fast after 3 attempts instead of burning ~3.5 minutes of backoff per re-queue (#512).

## [2.69.0] - 2026-12-26
### Added

- Downloads: .nzb files can now be queued — upload one or more .nzb files (or point at one already inside the download directory) and each becomes a task carrying its file/segment metadata; broken files are reported per file without aborting the rest of the batch. The NNTP client that downloads the segments arrives in a follow-up release (#506).

## [2.68.0] - 2026-12-26
### Added

- Universal Search: filter results by modification date (from/to) and by an upper size bound next to the existing minimum; results paginate with a "Load more" button so paging no longer re-walks the whole tree (#507).

## [2.67.0] - 2026-12-26
### Added

- Shared Links: links can now be password protected — an optional password at creation (stored as a salted PBKDF2 hash, never plaintext), a password prompt for recipients, timing-safe verification and a "Protected" badge in the list; the download counter and expiry keep working on protected links (#508).

## [2.66.0] - 2026-12-26
### Added

- Files: chunked uploads now resume — when a transfer fails, "Retry" continues from the last acknowledged chunk instead of re-sending the whole file; already-received chunks are never duplicated and a stale session safely falls back to a fresh upload (#509).

## [2.65.0] - 2026-12-26
### Added

- Files: folder upload — the toolbar's new "Upload folder" button picks a whole directory; every file is queued with its relative path, nested folders are recreated in the destination, and each file gets its own progress row with cancel/retry in the shared upload panel (#510).

## [2.64.1] - 2026-12-25
### Fixed

- Download Manager: HTTP 401 ("Unauthorized") responses from a file hoster are now treated as permanent failures and are no longer retried with the 60/120/240 s backoff — an expired or protected link fails immediately instead of hammering the provider for ~7 minutes (#511).

## [2.64.0] - 2026-12-25
### Added

- Download Manager: remote task adding — `POST /api/downloads/jobs` accepts one or many URLs (with optional category and destination) authenticated with your JWT or the account API key, so tasks can be queued from a phone or script without opening the EthOS window (QNAP myDownload / DSM parity). Duplicate URLs already in the active queue are reported instead of queued twice, and an invalid link fails only its own entry, never the whole batch (#505).

## [2.63.0] - 2026-12-25
### Added

- Download Manager: categories can carry an optional `name_pattern` (placeholders `{name}`, `{ext}`, `{category}`, `{date}`) applied once when a download completes — the finished file/folder is renamed inside its destination directory, DSM Download Station style (#502). Unsafe patterns (path separators, `..`, unknown placeholders) are rejected by the config API with a clear message, and changing the pattern later never touches already-completed tasks.

## [2.62.0] - 2026-12-25
### Added

- Backup Manager: rclone is now a package `system_requires` dependency — installing or updating the backup-manager package provisions rclone automatically through `ethos-system-deps`, and uninstalling it removes rclone when no other package needs it (#501). The missing-rclone message points at Package Center instead of re-running the installer; rclone left the core baseline in `setup_scripts/install.sh`.

## [2.61.0] - 2026-12-25
### Added

- Download Station: seeding ratio limits with auto-pause — torrent tasks (and whole categories) can carry `max_ratio` / `max_seed_minutes` / `seed_action` (`pause` or `remove`); once a finished download exceeds its limit the engine stops seeding and the task moves to *paused* (or is removed), category defaults inherit onto new tasks, and `/api/downloads/tasks` now reports uploaded bytes and the current share ratio (#500).

## [2.60.0] - 2026-12-25
### Added

- Network: new *EthOS servers* card — discovers other EthOS boxes on the LAN via mDNS (`_ethos._tcp`, browsed with `avahi-browse`), lists hostname, clickable URL, version and a *This server* badge; Refresh re-scans, results are cached ~8 s, and missing avahi/D-Bus degrades to a clear unavailable message instead of errors. New read-only endpoint `GET /api/network/peers` (#498).

## [2.59.0] - 2026-12-25
### Added

- Package Center / Backup Manager: pre-update restore points — every package update now snapshots the old version's config/compose before the directory swap (up to 5 points per package, oldest pruned). The Backup Manager window lists them under *Pre-update points* and rolls a package back to any point: the service is stopped, the snapshotted app directory and record restored, then started again; package data is never touched (ethos-packages#244).

## [2.58.80] - 2026-12-25
### Changed

- Installer: fresh installs no longer pull in Samba unconditionally — SMB shares arrive with the `ethos-shares` package through `ethos-system-deps`, and the core baseline (Storage/Files tools) is documented in `docs/ops.md` §2.1 (#400).

## [2.58.79] - 2026-12-25
### Fixed

- Podcasts: the feed cache is now bounded — probing many distinct feed URLs can no longer grow server memory without limit (#493).
- Package Center: finished job history is capped at the last 50 operations, so the jobs list no longer grows for the lifetime of the process (#493).

## [2.58.78] - 2026-12-25
### Fixed

- Cron: a hung `crontab` write is now killed after the 10 s timeout instead of leaking one process per timeout (#494).

## [2.58.77] - 2026-12-25
### Fixed

- Robustness: package installs no longer leave a zombie process behind after a timeout, file-event broadcasts fan out to all clients instead of blocking on one slow socket, and the Downloads task history is now capped in memory as well as on disk (#495).

## [2.58.76] - 2026-12-25
### Fixed

- Reliability: file-manager undo entries, the qBittorrent API key, terminal paste cleanup and photo ML tag suggestions are now written atomically — concurrent operations can no longer silently drop an undo entry, fight over the download API key or leak pasted temp files (#497).

## [Unreleased]

## [2.58.75] - 2026-12-25
### Fixed

- Offline media: service-worker range requests using the RFC 7233 suffix form (`bytes=-N`, used by players probing the end of a cached video/book/audio file) now serve the last N bytes instead of the first N (#496).

## [2.58.74] - 2026-12-25
### Fixed

- UI: the desktop shell loads `tokens.css` before `desktop.css`/`ethos-ui.css`, restoring the rounded corners (panels, cards, icons) and the typography/spacing token scale that silently fell back to zero because the desktop page never linked the token sheet (#492).

## [2.58.73] - 2026-12-25
### Fixed

- Logs: the redactor now also masks credential-bearing URLs (`scheme://user:pass@…`), `Authorization: Basic …` and `X-API-Key:` headers, PEM private-key blocks and provider API-key shapes (`sk-…`, `ghp_…`, `github_pat_…`) before anything is stored or pushed — tracebacks from camera/ffmpeg and HTTP clients can no longer leak embedded credentials into the log ring, `events.jsonl` or the WebSocket stream (#490).

## [2.58.72] - 2026-12-25
### Fixed

- Logs: a failed rotation of `events.jsonl` no longer resets the size counter to zero — the active file is re-synced (and front-trimmed) after a failed rotation, so a persistent failure (permissions, read-only remount) can no longer let the log file grow past its cap (#491).

## [2.58.71] - 2026-12-25
### Changed

- UI: typography and spacing now come from one documented token scale (`--font-*` / `--space-*` in `tokens.css`) — a mechanical 1:1 migration of the shared shell stylesheet with no visual change, kept on the scale by an extended guard test (#486).

## [2.58.70] - 2026-12-25
### Changed

- Icons: every desktop app (Settings, Files, Storage, Packages, Services and 19 more) now draws its chrome icons from the same documented size scale (`ICON_SIZES`) as the shell — a mechanical migration with no visual change, kept on the scale by an extended guard test (#488).

## [2.58.69] - 2026-12-25
### Changed

- Icons: the shell chrome now draws every icon from one documented size scale (`ICON_SIZES` sm/md/lg/xl in `core/icons.js`) instead of ad-hoc pixel sizes — no visual change, and a guard test keeps new chrome icons on the scale (#487).

## [2.58.68] - 2026-12-25
### Changed

- Disk Cleaner: the suggestion-sweep time budget (`ETHOS_DISK_CLEAN_SUGGESTION_BUDGET`) is now read and validated through the central settings in `backend/config.py` instead of a direct env lookup in the service (#483).

## [2.58.67] - 2026-12-25
### Fixed

- Dialogs: the danger (delete) and primary action buttons now take their colours from the theme tokens instead of hardcoded hex, so both light and dark themes stay consistent and accessible (#479).
- Buttons: disabled buttons now show the same not-allowed cursor everywhere — the app shell no longer shows a wait cursor on disabled controls (#479).
- Terminal: the A−/A+/Clear toolbar buttons drop their inline styles for the shared compact `.ui-tool-btn` class (#479).

## [2.58.66] - 2026-12-25
### Changed

- Overview: the dashboard now shows shimmer loading skeletons (shared `core/states.js` language) in every card and summary tile until the first data paint, instead of bare dashes — no layout jump when live values arrive (#480).
- UI: one shared `.ui-spinner` component on theme tokens with size modifiers replaces the duplicated `.spinner` rule and the inline 34 px override in the restart overlay; Files search/trash loading rings use it too (#480).

## [2.58.65] - 2026-12-25
### Added

- Services: the Service and Status table columns are now clickable sort headers with an arrow indicator and `aria-sort` state, sharing the new `core/table-sort.js` helper with the Processes app (#481).

## [2.58.64] - 2026-12-25
### Fixed

- Settings: "failed"/error status pills (tasks, backups, block-list) now render in the danger colour instead of a neutral base pill; the shared shell stylesheet defines the missing `.ui-pill.error`, `.ui-pill.ok` and `.ui-pill.warn` tones on the theme tokens (#478).

## [2.58.63] - 2026-12-25
### Fixed

- Files: the Properties dialog now fits narrow (360 px) screens instead of forcing a 420 px minimum that caused horizontal overflow (#464).
- Audit Log: the events table is wrapped in a horizontal-scroll container, matching every other app on mobile (#464).

## [2.58.62] - 2026-12-25
### Changed

- UI internals: remaining hard-coded border-radius values in the desktop shell stylesheet migrated to the shared token scale (`--ui-radius-*`), with gap tokens for 2/3/7/16/20 px — no visual change (#477).

## [2.58.61] - 2026-12-25
### Changed

- UI internals: border-radius values in the app shell stylesheet moved to a shared token scale (`--ui-radius-*`) — no visual change (#471).

## [2.58.60] - 2026-12-25
### Fixed

- Accessibility: notification toast fills and the bell badge now meet WCAG AA contrast (≥4.5:1) with white text in both light and dark themes (#472).

## [2.58.59] - 2026-12-25
### Added

- Network: choose LAN or Wi-Fi as the preferred uplink directly in the Network app, scan nearby Wi-Fi networks and connect (open/WPA2/WPA3 with a password modal, or reconnect to a saved profile without re-entering the password). Wired LAN remains connected as a fallback while Wi-Fi is preferred, and hosts without NetworkManager (e.g. systemd-networkd images) show a clear unavailable message instead of fake controls (#473, #475, #474).

## [2.58.58] - 2026-12-25
### Fixed

- Accessibility: `prefers-reduced-motion: reduce` is now respected on the task progress panel, login screen (spinner/error shake), Videos sheet, Books spinner and desktop toasts/window animations — motion-sensitive users no longer get entrance/spin/shake animations (WCAG 2.3.3) (#468).

## [2.58.57] - 2026-12-25
### Fixed
- Accessibility: the quick-add input in Notes, the text prompt sheet in Music and the search field in Books now have an accessible name independent of their placeholder (WCAG 3.3.2); the Videos and Books PWAs get a styled `:focus-visible` ring consistent with Notes (#469).

## [2.58.56] - 2026-12-25
### Fixed
- Accessibility: the keyboard focus ring on modal/primary/ghost/danger buttons is now clearly visible in the light theme (WCAG 1.4.11, ≥3:1 contrast); the dark theme is unchanged (#466).

## [2.58.55] - 2026-12-25
### Fixed
- Desktop accessibility: app icons are now keyboard-reachable (role=button, focus ring, Enter/Space opens them) and the shell has a "Skip to content" link that appears on first Tab (#467).

## [2.58.54] - 2026-12-25
### Fixed
- Touch targets: the topbar "Show Applications" button, dialog close buttons and the Files properties-dialog close button now have a ≥44 px hit area on phones/tablets (WCAG 2.5.5), without changing their look on desktop (#465).

## [2.58.53] - 2026-12-25
### Fixed
- Desktop shell on phones: the meta viewport now uses `viewport-fit=cover` and the topbar reserves the notch inset, so nothing renders under the cutout; full-screen app windows and Books use `100dvh` (with a `100vh` fallback), keeping bottom inputs reachable under iOS Safari's interactive toolbar (#463).

## [2.58.52] - 2026-12-25
### Added
- Files: a partially failed copy/move/paste now lists which files dropped out and why (first few, "+N more"), and the task row offers a Retry button that re-runs only the failed items (#462).

## [2.58.51] - 2026-12-25
### Added

- Files: long copy/move/trash/purge batches can be cancelled mid-run — a Cancel button on the task-center row stops the batch after the current item, reports how many items already finished, and never leaves half-copied state behind (#460).

## [2.58.50] - 2026-12-25
### Fixed
- Files: two renames racing onto the same target name can no longer silently overwrite each other — the no-overwrite check is now atomic (`renameat2` RENAME_NOREPLACE, per-target lock fallback), so the loser gets 409 and no file is lost (#461).

## [2.58.49] - 2026-12-25
### Fixed

- Config archive: disaster-restore backups now include `packages/system_deps.json`, so the map of OS dependencies EthOS installed itself survives an export→import and orphan cleanup keeps working after a restore (#459).

## [2.58.48] - 2026-12-25
### Added

- Packages: `runtime: venv` package services are now liveness-probed every minute — a service whose health port stops answering (wedged process) raises one Notification Center alert and is restarted automatically, bounded and rate-limited like crash restarts (#456).

## [2.58.47] - 2026-12-25
### Changed

- Updates: dependency installs (`ethos-update`, first-install script) now use the pinned `requirements.lock` instead of ranged `requirements.txt`, so server updates resolve to identical package versions; a CI guard fails when the lock drifts from `requirements.txt`, and the ops runbook documents lock regeneration plus the `.venv` rollback caveat (#457).

## [2.58.46] - 2026-12-25
### Added

- Storage: the USB tab now explains missing filesystem tooling instead of hiding it — when `mkfs.xfs`/`btrfs` are absent (e.g. a host updated without `xfsprogs`/`btrfs-progs`), admins see an “XFS / BTRFS unavailable — install …” hint and the Format/Partition dialogs list those filesystems as disabled options with the package name; `GET /api/storage/usb` gained an additive `missing_filesystems` field (#402).

## [2.58.45] - 2026-12-25
### Added

- Storage: new “Shares” tab — every shared folder under /mnt and /media with used space, quota limit and usage %, and an admin dialog to set or clear the limit; uploads, copies and moves that would exceed a share limit are refused with a clear message (#451).

## [2.58.44] - 2026-12-24
### Added

- Files: "Version history…" for any file — lists the versions stored by Backup Manager snapshots and restores a chosen one next to the current file without overwriting it (#452).

## [2.58.43] - 2026-12-24
### Added

- Secure SignIn: trwała ochrona logowania przed brute-force — licznik nieudanych haseł per IP z czasową blokadą o rosnącym oknie (15 min, ×2 za każde kolejne naruszenie, max 24 h), allowlist zaufanych IP/CIDR w `Settings → Sign-in`, lista zablokowanych adresów z odblokowaniem oraz wpisy audytowe przy każdej blokadzie i odblokowaniu (#453).

## [2.58.42] - 2026-12-24
### Added

- Task Scheduler: nowe miejsce `Settings → Tasks` ze wszystkimi zadaniami cyklicznymi (harmonogramy backupów + zadania cron) w jednym widoku — następne uruchomienie, ostatni wynik, czas trwania i przełącznik włącz/wyłącz zapamiętywany po restarcie (#454).

## [2.58.41] - 2026-12-24
### Fixed

- Pakiety: restart/aktualizacja pakietu nie jest już blokowana przez własny kontener publikujący zakres portów (np. EthOS VM Manager `18190-18194`) — preflight rozpoznaje zakresy z `docker ps`, a obce kontenery nadal blokują (#428).
- Pakiety: aktualizacja i instalacja pobierają świeży podpisany indeks zamiast kończyć się błędem „Manifest checksum does not match the signed index” po zmianie manifestu na `main` przez stary cache; przy niezgodności następuje jedno odświeżenie i ponowna weryfikacja, a zły manifest nadal jest odrzucany (#429).

## [2.58.40] - 2026-12-24
### Fixed

- Linki współdzielone: wygaszone linki są automatycznie usuwane ze store przy odczycie listy — panel „Udostępnij link" nie już się zapełnia martwymi wierszami, a plik stanu nie rośnie w nieskończoność (#424).

## [2.58.39] - 2026-12-24
### Fixed

- Trwałość stanu: wszystkie legacy zapisy JSON (konta, linki współdzielone, statystyki sieci, monitor zdrowia, pamięć montowań USB, pliki zadań obrazu systemu) przechodzą przez wspólny, zlockowany i kwarantannowany `json_store`; naprawiona też runda na stałej nazwie pliku tymczasowego `.tmp` przy równoległych zapisach (#425).

## [2.58.38] - 2026-12-24
### Fixed

- Unified Confirm: podwójne kliknięcie OK nie uruchamia ponownie asynchronicznego `onConfirm` (przyciski zablokowane na czas wykonania), a błąd callbacku trafia do logów zamiast znikać w ciszy (#422).

## [2.58.37] - 2026-12-24
### Fixed

- Reboot Server: nieudana próba restartu serwera (sieć nieosiągalna, nie-JSON odpowiedź, błąd HTTP) pokazuje toast z powodem zamiast milczeć — zachowanie zgodne z „Restart App" (#423).

## [2.58.36] - 2026-12-24
### Fixed

- Debrid (Real-Debrid / AllDebrid / TorBox): mutujące żądania POST (dodanie magnesu/torrenta, wybór plików) nie są już ponawiane przy 429/5xx/zerwaniu sieci — jeśli provider przyjął żądanie, ale odpowiedź się zgubiła, retry nie tworzy duplikatu torrenta na koncie; takie błędy są zgłaszane od razu zamiast cichego powtórzenia (#420).

## [2.58.35] - 2026-12-24
### Fixed

- Transcode: rejestr jobów `_jobs` ma teraz ewikcję — po zakończeniu (done/error) zachowanych jest najnowsze 64 wpisy, więc pamięć nie rośnie liniowo z liczbą transkodowanych plików w cyklu życia procesu; statusy running/queued i ponowne żądania po ewikcji działają jak dotąd (#421).

## [2.58.34] - 2026-12-24
### Fixed

- Logi: błędy operacji plikowych (Nowy folder/plik, Kosz, trwałe usuwanie) i odświeżania ikon pakietów w App Drawer trafiają teraz do zunifikowanego Log Viewer (`browser:files` / `browser:app-drawer`) z kontekstem operacji, zamiast kończyć się tylko toastem; guard test wykrywa przyszłe apki z `catch` bez loggera (#397).

## [2.58.33] - 2026-12-24
### Changed

- Storage: sweeper retencji przycina stare pliki kwarantanny (`*.corrupt-*.json`) i backupy migracji schematów (`*.vN-*.json`) store'ów JSON — na store zostają 3 najnowsze sztuki każdego rodzaju, reszta jest usuwana z logiem INFO; DATA_DIR nie płuduje już przy powtarzalnych uszkodzeniach i upgrade'ach (#418).

## [2.58.32] - 2026-12-24
### Fixed

- Logs: powtarzający się błąd po restarcie serwera pokazuje teraz jeden wpis z poprawnym count zamiast wielu zduplikowanych wierszy z rozbitymi licznikami (merge snapshotów dedupe przy wczytaniu `events.jsonl`, #417).

## [2.58.31] - 2026-12-24
### Security

- Dependency security: piny `Pillow` i `cryptography` podniesione (`>=13,<14` / `>=50,<52`) — pip-audit zgłaszał 45 podatności z dostępnymi fixami (43 CVE Pillow m.in. GHSA-78g4-xqwv-q3g8, PYSEC-2026-3552 cryptography); pillow przetwarza niezaufane obrazy użytkowników, więc luki musiały być domknięte (#416).

## [2.58.30] - 2026-12-24
### Added

- Package Center: karta każdej aktualizacji w zakładce **Updates** pokazuje zwięzły opis zmian z `changelog` nowej wersji, zwinięty domyślnie pod „What's changing?"; pakiet bez pola `changelog` renderuje się bez tej sekcji (#406).

## [2.58.29] - 2026-12-24
### Fixed

- Package Center: aktualizacja i restart pakietu compose nie są już blokowane przez jego własne działające kontenery — preflight portów pomija porty należące do tego samego projektu compose (np. `mail-server` na porcie 25/465/587/993), nadal blokując porty zajęte przez obce kontenery (13e71c6, #414).

## [2.58.28] - 2026-12-24
### Fixed

- Package Center: zakładka **Updates** pokazuje teraz przycisk **Odinstaluj** obok **Update** — pakiet z dostępną aktualizacją można usunąć bez przełączania do zakładki Installed; render akcji kart pochodzi z jednej funkcji (3fcb6b5, #407).

## [2.58.27] - 2026-12-23
### Changed

- Storage: zakładka NFS usunięta z aplikacji Storage — eksporty NFS obsługuje wyłącznie pakiet `ethos-shares` (Package Center → Shares → NFS); rdzeniowe API `/api/shares/nfs*` bez zmian (#399).

## [2.58.26] - 2026-12-23
### Fixed

- Music PWA: nieudane odtwarzanie utworu zostawia teraz czytelny wpis błędu w Log Viewer (`browser:music`, „Music playback failed”) z kontekstem utworu, źródła, probe streamu i stanu sieci — bez tokenów; wcześniej awaria kończyła się tylko toastem (#389).

## [2.58.25] - 2026-12-23
### Fixed

- Log Viewer: źródła pakietowe w drzewie logów pokazują czytelne nazwy z manifestów (np. „EthOS VM Manager") zamiast surowych identyfikatorów (`vmm`, `domains`); id pakietu zostaje w podpowiedzi, a historyczne/niezainstalowane pakiety mają fallback do id (#390).

## [2.58.24] - 2026-12-23
### Fixed

- Logi pakietów: rutynowe logi dostępowe (HTTP 2xx/3xx, healthchecki) z usług `runtime: venv` nie są już zapisywane jako `warning` — klasyfikacja po statusie/treści linii (5xx/ERROR/Traceback → error, 4xx/WARNING → warning, reszta → info), dzięki czemu filtr „warning" w Log Viewer znów pokazuje prawdziwe problemy (#391).

## [2.58.23] - 2026-12-23
### Fixed

- Firewall: reguły UFW dla podsieci Docker z podanym źródłem i portem (np. `ethos-docker` 22/445/9000) mają teraz poprawną składnię `allow from <podsieć> to any port <port> proto tcp` — UFW 0.36 odrzucało wcześniejsze `allow <port>/tcp from <źródło>` ("Wrong number of arguments"), przez co reguły nie były dodawane, a reconcile powtarzał błąd w pętli (#392).

## [2.58.22] - 2026-12-23
### Fixed

- Settings: brak wdrożonego APK (np. EthOS Photos) nie generuje już ostrzeżenia przy każdym otwarciu — serwer loguje je raz na aplikację, a wiersz APK pokazuje neutralny stan "Not deployed" zamiast mylącego "No build info" / błędu w konsoli (#393).

## [2.58.21] - 2026-12-23
### Fixed

- Photos: puste zakładki Faces/Blurred po instalacji silnika Photos ML — analizy nie uruchamia się już automatycznie przy rescanie, tylko jawnym `POST /api/gallery/ml/scan` (feed wyłącznie widocznych zdjęć + pass sharpness); nowy `GET /api/gallery/ml/status` pokazuje stan silnika, postęp twarzy, sharpness i liczniki scored/unscored (#405).

## [2.58.20] - 2026-12-23
### Fixed

- Log Viewer: restart/aktualizacja core przy otwartym streamie logów nie loguje już „Exception in ASGI application" — anulowanie zadania przy graceful shutdown zamyka strumień cicho i sprząta proces `tail`/`journalctl`/`docker logs` (#395).

## [2.58.19] - 2026-12-23
### Fixed

- Backup Manager: obraz bez tagu (dangling) nie wywraca już całego backupu — discovery pomija taki obraz z warningiem zamiast tworzyć niepoprawną referencję `<sha256:...>`, a błąd eksportu jednego obrazu w projekcie compose jest raportowany jako warning i backup kontynuuje (#396).

## [2.58.18] - 2026-12-23
### Fixed

- Docker Manager: `GET /api/docker/engine/jobs/{job_id}` wymaga teraz roli admin (`require_admin`) — spójnie z pozostałymi trasami `/api/docker/*`; niu-admin dostaje 403 zamiast móc odpytywać status zadania instalacji silnika (#398).

## [2.58.17] - 2026-12-23
### Fixed

- Music PWA: utwory z YouTube znów się odtwarzają — `/api/music/stream` wybiera bezpośredni strumień `protocol=https` (progresywny mp4 format 18) zamiast playlisty HLS `m3u8_native`, której `<audio>` nie odtworzy; HLS jest odrzucany czytelnym błędem zamiast cichego 206 z playlistą (#388).

## [2.58.16] - 2026-12-23
### Fixed

- Music PWA: niepobrane odcinki podcastów znów się odtwarzają — enklouzy idą przez proxy audio NAS (`/api/music/episode-audio?url=…`) zamiast bezpośredniego CDN, który blokował CSP `media-src` (#384).

## [2.58.15] - 2026-12-23
### Fixed

- Code Editor → Source Control: “open diff” now opens the Git Diff window on first use in a fresh session — the hand-off no longer goes through a dead app wrapper left over from when Git Diff and the Code Editor moved to Packages (#383).

## [2.58.14] - 2026-12-23
### Fixed

- NFS: the “Install NFS server” button on Storage → NFS now works on hosts updated through the normal update path — the missing `nfs-kernel-server` sudoers rule ships via the provisioning manifest (`deploy/provision.json`), which core updates re-apply automatically (#377).
- NFS: install failures report the real cause (e.g. a missing/stale sudoers rule with the exact fix) instead of a generic “Failed to install the NFS server” (#377).
- NFS: reinstalling after the package was removed really runs apt again — the helper’s installed-check no longer passes for `config-files` leftovers (#377).

## [2.58.13] - 2026-12-23
### Fixed

- Photos: the Faces and Blurred Images panels no longer stay empty forever — after every library rescan the core now feeds the visible photo paths to the Photos ML engine and starts the sharpness pass automatically, so face clusters and blur scores populate without a manual trigger (#381).

## [2.58.12] - 2026-12-23
### Fixed

- Music: playing a track without the Music Engine installed (or while it is down) no longer fails silently — the `/music` PWA shows a toast with the install instruction and the player switches to a visible "Playback failed" state instead of pretending to play (#378).

## [2.58.11] - 2026-12-23
### Fixed

- Music: the "engine not installed" message on the download path is now a single English sentence with the install instruction — no more duplicated Polish+English toast in the `/music` PWA (#379).

## [2.58.10] - 2026-12-23
### Fixed

- Packages: a `venv` package whose declared service port is already taken (e.g. by another package's port remap) now installs/updates/starts on a free port nearby instead of failing with "Port N is already in use" — the record carries the effective port and `port_remap`, sticky across updates like compose packages (#375).

## [2.58.9] - 2026-12-23
### Fixed

- System logs: the "Memory pressure HARD" warning no longer floods journalctl and /api/logs while the box hovers at the memory threshold — it is throttled to at most one line per 15 minutes; low-memory notifications are unchanged (#367).

## [2.58.8] - 2026-12-23
### Fixed

- Packages: starting an install/update/uninstall while another operation is already running for the same package (or under hard memory pressure) now answers a clean 409/503 with a readable message instead of a 500 with a server traceback (#365).

## [2.58.7] - 2026-12-23
### Fixed

- App updates: an APK update manifest the service user cannot read (bad permissions on `apks/`) no longer answers `GET /api/app/version` with a misleading 500 "Corrupt update manifest" — it now returns 503 "Update manifest unreadable" with an actionable ERROR log pointing at the apks directory permissions (#366). Genuinely corrupt JSON still reports 500 Corrupt.

## [2.58.6] - 2026-12-23
### Fixed

- Sharing: a failed Samba reload no longer reports "previous config could not be restored" — when the config file was rolled back but only `systemctl reload` failed, the error now says the config was restored and the service reload failed (check sudoers/systemctl availability); smbd keeps running with the previous config either way (#360). The reload also tries the absolute systemctl paths pinned in sudoers (`/usr/bin/systemctl`, `/usr/local/sbin/systemctl`) alongside the bare name, so install-time-path drift cannot silently break share updates.

## [2.58.5] - 2026-12-23
### Fixed

- Package Center: updating a compose package now checks its published ports before the download/deploy and fails with "Port N is already used by X" instead of burning the whole update and dying inside `docker compose up` (#363). A failed update removes the containers from the attempt before restoring the backup, so a retry after freeing the port passes, and a rollback whose service never comes up no longer claims "previous version restored".

## [2.58.4] - 2026-12-23
### Fixed

- Package Center: compose packages that publish a port through a variable (`"${MAIL_WEBMAIL_PORT:-8096}:80"`, mail-server webmail) are now checked by the install-time port preflight instead of dying inside `docker compose up` with a raw bind error (#361). `start`/`restart` also preflight the published ports before starting and remove partial containers when `up` fails, so a retry after freeing the port passes.

## [2.58.3] - 2026-12-23
### Fixed

- Package Center: installing a package that exposes its panel on the LAN without a login (`ui.expose: "lan"` + `ui.auth: "none"`) now always asks for explicit port confirmation — including the one-click Install on the package card, which used to skip the consent dialog (#359). The server also refuses such installs without the acknowledgement flag.

## [2.58.2] - 2026-12-23
### Added

- NFS Exports: when the NFS server is missing, the card now offers an **Install NFS server** button — after confirmation EthOS installs `nfs-kernel-server` through its privileged helper (`ethos-system-deps`, one argument-exact sudoers rule per action, no wildcard), reloads `/etc/exports` with `exportfs -r` and re-validates the card instead of showing a manual apt hint (#357).

## [2.58.1] - 2026-12-23
### Fixed

- Package Center: deleting unused package data no longer fails with a bare 500 when a container created uid-owned `0700` directories (e.g. Grafana, uid 472) — everything deletable is removed and the response, notification and orphan row report exactly which paths stayed and why; `uninstall(remove_data=1)` shares the same tolerant delete helper (#358).

## [2.58.0] - 2026-12-23
### Added

- NFS exports: the Storage app gains an NFS tab (admin) to add, enable/disable and delete EthOS-managed NFS exports — paths and client specs are validated before `/etc/exports` is written, foreign entries in the file are preserved, and a failed `exportfs` reload rolls the change back (#355).

## [2.57.76] - 2026-12-23
### Fixed

- Package installs: compose services pinning more `cpus`/`mem_limit` than the host has now fail in preflight with a message naming the service, field and host capacity — instead of a raw docker CPU-range error at the start step (plex/jellyfin on small hosts, #353).

## [2.57.75] - 2026-12-23
### Fixed

- Files (mobile): tapping a folder or file now opens it in the default phone layout (card grid) — previously taps did nothing there, because the card shell kept the File Manager actions without a window host (#350).

## [2.57.74] - 2026-12-23
### Fixed
- Package Center: packages that publish privileged ports (mail-server's SMTP 25/465/587, IMAPS 993) install again — the port preflight no longer reports a free privileged port as "already used" when EthOS runs as the unprivileged service user; it now falls back to a listener check instead of a bind probe (#352).

## [2.57.73] - 2026-12-22
### Fixed
- Package Center: installing a compose package now checks **every** host port its docker-compose.yml publishes (SMTP/IMAPS/webmail and friends, not just the UI port) before anything is downloaded or deployed — a collision fails with a readable message naming the port and the container holding it instead of a raw docker bind error after deploy; a failed install also removes the containers the attempt created, so retrying after freeing the port works (#348).

## [2.57.72] - 2026-12-22
### Added
- Cron: managed jobs now track their executions — run a job on demand (`POST /api/cron/{id}/run`), browse recent history (`GET /api/cron/{id}/runs`) and see the last result (`last_run`) right in the job list; scheduled runs fire through a logging wrapper so both manual and timed runs are recorded, capped at the last 50 per job (#334).

## [2.57.71] - 2026-12-22
### Fixed
- Shares package: deleting a share or Samba account again opens the confirmation dialog — the #239 refactor wired `ctx.modal.confirm` to the wrong modal implementation, so object-form confirmations (Shares, Backup Manager, Download Manager and others) never appeared (#330).

## [2.57.70] - 2026-12-21
### Added
- Package Center: the “Phone apps” shelf now also carries a discovery card for the `/music` PWA — open link, copy install link, add-to-homescreen instructions and a per-browser “installed” marker; playlists, radio and podcasts from the Music collection with offline downloads (#323).

## [2.57.69] - 2026-12-21
### Added
- Package Center: the “Phone apps” shelf now also carries a discovery card for the `/books` PWA — open link, copy install link, add-to-homescreen instructions and a per-browser “installed” marker; reads and listens to EPUB/PDF/audiobooks from the Books library with offline support (#325).

## [2.57.68] - 2026-12-21
### Added
- Package Center: the “Phone apps” shelf now also carries a discovery card for the `/notes` PWA — open link, copy install link, add-to-homescreen instructions and a per-browser “installed” marker; shares the Sticky Notes store and reminder push (#326).

## [2.57.67] - 2026-12-21
### Added
- Package Center: the “Phone apps” shelf now also carries a discovery card for the `/terminal` PWA — open link, copy install link, add-to-homescreen instructions and a per-browser “installed” marker; admin accounts only, like the terminal itself (#327).

## [2.57.66] - 2026-12-21
### Added
- Package Center: new “Phone apps” shelf with a discovery card for the `/videos` PWA — open link, copy install link, add-to-homescreen instructions and a per-browser “installed” marker (#324). First step of the PWA shelf pattern from `docs/pwa-apps-inventory.md`.

## [2.57.65] - 2026-12-21
### Added
- Music: playback phase timing (#304) — every played track logs one line with resolve / first-byte / canplay / play durations (console `[music-perf]` + Logs app as “Music playback phases”), so stream latency can be measured without guessing. Measurement only; playback behaviour is unchanged.

## [2.57.64] - 2026-12-21
### Fixed
- Music: YouTube playback no longer fails at random with “Could not play… Check your connection” — a transient resolve failure (YouTube bot-check, engine hiccup) now gets one bounded retry on the server before the player sees an error (#268).

## [2.57.63] - 2026-12-21
### Added
- Packages: optional per-package-service memory cap — a venv package may declare `python.memory_mb` (128–32768 MiB); the service then runs under an address-space limit, so a leaking package degrades to a bounded restart + notification instead of pressuring host RAM. Opt-in only; existing packages keep today's behaviour (#292).

## [2.57.62] - 2026-12-21
### Security
- Systemd unit: the NAS service now runs with a tested sandbox (private /tmp, read-only kernel tunables/modules/cgroups, no realtime scheduling or personality changes) — `systemd-analyze security` exposure 9.2 UNSAFE → 7.7 EXPOSED; sudo helpers (Samba, firewall, USB, power), file operations, uploads, downloads and transcoding verified on the QA VM (#37).

## [2.57.61] - 2026-12-21
### Added
- Updates: installs without a git checkout can now update from Settings — every release publishes a signed tarball (`releases/dist/v<version>.tar.gz`) whose sha256 is pinned in the signed index; the update helper verifies it, swaps the code tree while keeping `.venv` and data, and rolls back to a captured backup on failure (#39).

## [2.57.60] - 2026-12-21
### Fixed
- Package Center: the catalog detail view now shows screenshot previews for packages that ship screenshots (Kanban, Sticky Notes, Tic-Tac-Toe) — images load through the core icon proxy so the strict CSP allows them (#289).

## [2.57.59] - 2026-12-21
### Fixed
- Universal Search: the Retry button on the error card now works — clicking it re-runs the search instead of leaving a dead error state (#281, audit #63 F1).

## [2.57.58] - 2026-12-21
### Fixed
- Universal Search: concurrent searches are now sequenced — a newer search aborts the previous request so a late response can never overwrite newer results, and the Search button is disabled while a search runs (no double-submit); type chips expose `aria-pressed` (#282, audit #63 F2).

## [2.57.57] - 2026-12-21
### Changed
- Shared Links: table rows now use the shared `.ui-*` classes from the design system instead of inline styles (audit #66 F-style consistency; no visual change in light, dark or narrow layouts) (#280).

## [2.57.56] - 2026-12-21
### Security
- Shared Links: `GET /api/share-links` now shows non-admins only their own links (public tokens of other users' links no longer leak), and revoking a link requires being its owner or an admin — legacy links without an owner are admin-only (#278, audit #66 F-authz).

## [2.57.55] - 2026-12-21
### Fixed
- Shared Links: the Retry button on the list error card now works — clicking it re-fetches the links and restores the table instead of doing nothing (#279).

## [2.57.54] - 2026-12-21
### Fixed
- Sharing: the “Access” button now opens its modal immediately with a loading skeleton instead of waiting silently for the effective-permissions report; double-clicking can no longer stack two modals, and load failures show an error state plus a notification (#276).

## [2.57.53] - 2026-12-21
### Fixed
- Sharing: the Updated/Shared date columns now show date + hour, so grants updated several times a day are unambiguous (#277).

## [2.57.52] - 2026-12-21
### Fixed
- Sharing: a failed section load (e.g. "Shared by me") now shows an error card with a working Retry button instead of a dead-end — you can re-probe without switching sections (#275).

## [2.57.51] - 2026-12-21
### Fixed
- SMART: the Short/Long/Abort self-test buttons are hidden for non-admin accounts — those actions are admin-only on the backend, so non-admins no longer see buttons that end in a raw 403 toast; admins see everything unchanged (#273).

## [2.57.50] - 2026-12-21
### Fixed
- SMART: a failing `/api/smart/raid` fetch now renders an error card with Retry in the RAID panel instead of silently emptying it (#274).

## [2.57.49] - 2026-12-21
### Added
- Storage: long USB operations (Format, Partition, Initialize, Relabel, Delete partition) now report through the shared task panel — a progress row appears while `mkfs`/`parted` runs and ends as done or failed (with an error toast), so you always see that the operation is alive (#272).

## [2.57.48] - 2026-12-21
### Fixed
- Storage: role-aware UI for non-admin accounts — the destructive USB action buttons (Mount/Unmount/Rename/Format/Delete/Partition/Initialize) are hidden because those endpoints are admin-only, and the Snapshots tab now shows a clear “Admin access required” message instead of a raw 403 error card; admins see everything unchanged (#271).

## [2.57.47] - 2026-12-21
### Fixed
- Terminal PWA: touch targets now meet WCAG 2.5.5 (≥44 px) — the tab close × (15×13→44×44, tabs gain a 100 px minimum so the label stays a comfortable tap zone), the new-tab + (30→44), the topbar menu button (34→44), all menu rows incl. Sign out/Open desktop (32→44), the command-alerts select (28→44), the login fields + Sign in button and the completion chips; a Playwright guard measures every visible control on login/main/menu/suggestions in both themes and checks horizontal scroll (#270).

## [2.57.46] - 2026-12-21
### Fixed
- Notes PWA: touch targets now meet WCAG 2.5.5 (≥44 px) — Note/Task mode pills (21→44), filter chips (25→44), per-note actions pin/archive/delete (30→44), the checklist checkbox keeps its 18 px look but gains a 44×44 hit area via a label overlay, the add-item button (32→44), the topbar menu button (34→44), search/quick-add inputs (38/43→44) and login fields + menu rows all reach 44 px; a Playwright guard measures every visible control on login/home/menu in both themes and checks horizontal scroll (#269).

## [2.57.45] - 2026-12-21
### Fixed
- Videos PWA: the sort/genre selects in the library tabs are readable again in the light theme — `.vd-select` now uses the theme tokens (measured 14.16:1 light / 14.04:1 dark, was 1.12:1 white-on-white) while the player controls keep their cinematic overlay; a static contrast guard covers both themes (#266).

## [2.57.44] - 2026-12-21
### Fixed
- Videos PWA: touch targets now meet WCAG 2.5.5 (≥44 px) — library tabs (30→44), sort/genre selects (36→44), topbar icon buttons (40→44), the search input and all `.vd-btn` actions incl. sign-in (42→44) and menu items gain a 44 px minimum; a Playwright guard measures every visible control on login/home/menu/search/library in both themes and checks horizontal scroll (#267).

## [2.57.43] - 2026-12-21
### Fixed
- Music PWA: the sign-in form now actually logs in — the submit handler was only wired after the app started, so on a first visit clicking "Sign in" sent the credentials in the URL (browser history and access logs) and never completed the login; a Playwright regression test now drives the real form (#263).

## [2.57.42] - 2026-12-21
### Fixed
- Music PWA: home tile labels now meet WCAG AA contrast (≥4.5:1) in both themes — the Radio and Library tiles use darkened backgrounds (#117a06 / #3b5fc0), measured 5.51:1 and 5.86:1 against the white label, including the hover state (#264).

## [2.57.41] - 2026-12-21
### Fixed
- Music PWA: touch targets now meet the 44 px minimum (WCAG 2.5.5) — filter chips, library tabs, small buttons and the Settings selects/checkboxes gained a transparent hit-area extension (same technique as the icon buttons) with the visual layout unchanged (#265).

## [2.57.40] - 2026-12-21
### Changed
- Files & Terminal: hardcoded inline colours replaced with theme tokens — read-only badges, storage usage, error/success states and sidebar icon accents now follow the light/dark theme system consistently, and a guard test keeps new loose hex colours out of the Files/Terminal code (#81).

## [2.57.39] - 2026-12-21
### Fixed
- Services: the app is no longer shown to non-admin accounts — every Services endpoint is admin-only, so the icon/drawer entry was a dead window (#259).

## [2.57.38] - 2026-12-21
### Fixed
- Services: the EthOS NAS card now refreshes on every visit to its tab and with the 30 s auto-refresh while the tab is active — the Running/Stopped badge, port and boot state no longer go stale after a restart or enable toggle (#260).

## [2.57.37] - 2026-12-21
### Fixed
- Setup: re-running `setup_service.sh` now takes `ETHOS_DATA_DIR` from `/etc/ethos-nas/ethos.env` when writing the update-helper confs, so moving the data directory no longer splits the backend and the privileged update helpers apart (#122).

## [2.57.36] - 2026-12-21
### Added
- Settings → About self-check (doctor): a new `user-accounts-helper` check probes the installed root helper with a read-only action, so a stale `ethos-user-accounts` that breaks Users/Groups with silent 500s is now reported instead of hidden (#258).

## [2.57.35] - 2026-12-21
### Fixed
- Settings: a section that degrades inline (e.g. Groups when the account helper fails) no longer keeps the shell pill at "Ready" — it now shows a "Degraded" pill matching the inline error, and recovers to "Ready" once the endpoint answers again (#256).

## [2.57.34] - 2026-12-21
### Fixed
- Settings: the Retry button on error cards (failed section load, Alerts delivery config, Remote/DDNS) actually reloads the section instead of doing nothing (#257).

## [2.57.33] - 2026-12-21
### Fixed
- Offline downloads (Music/Books/Videos PWAs): the "downloaded — saved to device" notification now renders in English like the rest of EthOS, closing the last Polish UI copy from the Music/Books i18n effort (#132).

## [2.57.32] - 2026-12-21
### Fixed
- Docker Engine provisioning: fresh installs from Docker's official repository no longer fail with "repository is not signed" — the helper keeps Docker's signing key armored (apt ignores binary keys in `*.asc`), pins both the original and the 2025/26 rotation fingerprints, and retries after a failed run are self-healing instead of wedged (#154).

## [2.57.31] - 2026-12-21
### Fixed
- Error toasts across the app now show the server's real explanation (e.g. the permission detail behind a 403) instead of a bare "HTTP 403" — Files, Overview, wallpaper, file picker and package ribbons all share one error path (#29).

## [2.57.30] - 2026-12-21
### Fixed
- Photos/Moments: the Highlights feed (stats, timeline, highlights, month expand) no longer shows "0 memories" — the moments endpoints now resolve the caller's own gallery library instead of always reading an empty default one (#255).

## [2.57.29] - 2026-12-21
### Changed
- Desktop shell: internal reorganisation — `app.js` is back to imports + wiring (568 → 149 lines); the package window renderers moved to `package-windows.js`, the topbar clock/resource chip to `core/topbar-metrics.js`; no behaviour change (#239).

## [2.57.28] - 2026-12-21
### Changed
- Files: internal reorganisation — keyboard shortcuts, breadcrumb/pathbar + history navigation, the directory loader/status bar and upload + real-time file events moved to their own modules; no behaviour change (#246).
### Fixed
- Files: Enter on a selected item opens it again — the keyboard handler referenced a helper that went missing in an earlier module split (#246).

## [2.57.27] - 2026-12-21
### Changed
- Files: internal reorganisation — grid/list rendering, the thumbnail queue (incl. video thumbnails) and the sort menu moved to their own module; no behaviour change (#244).

## [2.57.26] - 2026-12-21
### Changed
- Files: internal reorganisation — clipboard copy/cut/paste/undo, background-op tracking and the rename/download helpers moved to their own module; no behaviour change (#247).

## [2.57.25] - 2026-12-21
### Changed
- Files: internal reorganisation — favorites/shared sidebar, drawer and touch wiring moved to their own module; no behaviour change (#245).

## [2.57.24] - 2026-12-21
### Changed
- Files: internal reorganisation — drag & drop (upload + item moves) and marquee selection moved to their own module; no behaviour change (#242).

## [2.57.23] - 2026-12-21
### Changed
- Files: internal reorganisation — ZIP download and archive extraction moved to their own module; no behaviour change (#243).

## [2.57.22] - 2026-12-20
### Changed
- Files: internal reorganisation — the preview panel, properties dialog and shortcuts sheet moved to their own module; no behaviour change (#241).

## [2.57.21] - 2026-12-20
### Changed
- Files: internal reorganisation — the video player moved to its own module; no behaviour change (#235).

## [2.57.20] - 2026-12-20
### Changed
- Files: internal reorganisation — the context menu moved to its own module; no behaviour change (#236).

## [2.57.19] - 2026-12-20
### Changed
- Files: internal reorganisation — the in-window search moved to its own module; no behaviour change (403db2a, #237).

## [2.57.18] - 2026-12-20
### Changed
- Files: internal reorganisation — the Trash view moved to its own module; no behaviour change (8fd3eb9, #238).

## [2.57.17] - 2026-12-20
### Changed
- App windows: the last decorative emoji in app chrome (Settings, Packages, Services,
  Process Manager, Storage, Network, Cron, Search, Share links, Sharing, SMART, Audit,
  Logs, Overview, Access Control — headers, buttons and tags) now render as stroke SVG
  icons from the shared icon set, consistent across both themes; a guard test keeps new
  emoji out of the app/core chrome.

## [2.57.16] - 2026-12-20
### Changed

- Files and Terminal: the remaining decorative emoji (trash, upload, favorite
  star, search, error marks and more) now render as the shared stroke-icon set
  (`core/icons.js`, `uiIcon`) — one icon module, theme-coloured glyphs in both
  light and dark themes (#233).

## [2.57.15] - 2026-12-20
### Changed

- Desktop shell: app icons, desktop/taskbar/drawer context menus, the command
  palette and window title bars render one stroke-icon set (`core/icons.js`,
  `uiIcon`) instead of decorative emoji — glyphs inherit the theme text colour
  and look identical in light and dark themes (#229).

## [2.57.14] - 2026-12-20
### Changed

- Desktop shell: the login screen and first-run setup are styled by
  `static/css/login.css` and driven by `static/js/login.js` / `static/js/theme.js` —
  `index.html` drops below 300 lines with no inline style or app-script blocks (#232).
- Terminal: status colours (pills, errors, notification accents) follow the shared
  theme tokens instead of hardcoded hex values; the accent token now provably
  propagates to the desktop, Files and Terminal (#232).

## [2.57.13] - 2026-12-20
### Changed
- Desktop shell internals: the desktop/chrome stylesheet (topbar, taskbar, desktop icons, wallpapers,
  window chrome, app drawer, notification center, modals/toasts, badges/alerts/buttons) moved out of
  `index.html` into its own `static/css/desktop.css` (code-health split, #230). Rendering is unchanged
  in both themes; the primary-button colour now follows the `--accent` token.

## [2.57.12] - 2026-12-20
### Changed
- Files: the file-manager stylesheet moved out of `index.html` into its own `static/css/files.css`
  (code-health split, #231). Rendering is unchanged in both themes; the remaining hardcoded colours
  are now theme tokens.

## [2.57.11] - 2026-12-20
### Fixed
- File Manager on phones: tapping a folder/file now opens it also when the browser reports a viewport
  wider than 768 px (phone in landscape, tablet, "Desktop site" mode). Touch-mode detection is now
  input-based (`pointer: coarse` + `hover: none`) instead of width-only; narrow-viewport behaviour and
  mouse devices are unchanged (#228).

## [2.57.10] - 2026-12-20
### Changed
- Files app internals: the search debounce handle moved off `window` into module scope; the last three
  cross-module/cross-repo globals (`__ethosProgressNoPanel`, `__fmGalleryCtx`, `__fmProjectCtx`) are now
  documented in `core/globals.js`, and a guard test rejects any new undocumented global. Completes the
  P3-03 window-globals cleanup (#215/#30). No behaviour change.

## [2.57.9] - 2026-12-20
### Changed
- File Manager internals: every inline click handler now uses `data-action` attributes with delegated
  listeners (`core/delegate.js`); the ~47 `window.fm*` globals are gone — only the documented bridges in
  `core/globals.js` remain. No behaviour change (#212/#30).
### Fixed
- Files: grid/list view switching and the hidden-files toggle work again — the view controls lost their
  `fmLoad` reference when v2.57.8 removed the window bridges (#214 regression, caught by #212 QA).

## [2.57.8] - 2026-12-20
### Changed
- Desktop shell internals: `app.js` `window.*` globals reduced from 42 to the documented intentional set in
  `core/globals.js` — dead bridges removed, File Manager state shared through ES module imports instead of
  window slots, package action hooks exported as module bindings. No behaviour change (#214/#30).

## [2.57.7] - 2026-12-20
### Changed
- Desktop shell internals: the `window.*` compatibility hooks of the small modules (Packages, Terminal,
  App Drawer, desktop icon registry) are now module-scoped or documented in `core/globals.js`; dead hooks
  were removed and closing the app drawer from a desktop pin-drop uses an internal event instead of a
  global (no behaviour change — #215/#30).

## [2.57.6] - 2026-12-20
### Changed
- Desktop shell internals: the last inline `onclick` string handlers (topbar theme toggle, login password
  eye, desktop icons) now use `data-action` attributes with delegated listeners via a new shared
  `core/delegate.js` helper; intentional `window.*` globals are documented in a new `core/globals.js`
  (no behaviour change — groundwork for CSP hardening, #213/#30).

## [2.57.5] - 2026-12-20
### Fixed
- Books PWA: the app opens again after an offline reload — the service worker now serves precached
  modules even when the server's `Vary: Origin` header would otherwise miss the cache match, so the
  shell (and every standalone PWA module graph) boots without a network (#211).

## [2.57.4] - 2026-12-20
### Changed
- Music: search, library state/playlists, catalogs, media relays and download/batch logic moved out of
  the router into `services/music_*` — identical `/api/music/*` contracts, router now a thin wiring
  layer (2266 → 455 lines; the residual is the test-pinned SSRF guard) (#24).

## [2.57.3] - 2026-12-20
### Changed
- Code Editor: syntax-check, project search / go-to-definition and the recent-projects store moved
  out of the router into `services/syntax_check_service.py`, `services/code_search_service.py` and
  `services/editor_projects_service.py` — identical `/check`, `/search`, `/definition` and recents
  contracts, router now a thin wiring layer (877 → 373 lines) (#208).

## [2.57.2] - 2026-12-20
### Changed
- Code Editor: the git porcelain (34 `/api/editor/git/*` operations) moved out of the router into
  `services/git_service.py` as plain functions — directly testable without HTTP, identical API
  contracts; new `tests/test_git_service.py` covers the service without a server (#207).

## [2.57.1] - 2026-12-20
### Changed
- Docker: the container/image/volume/compose router was split into focused services
  (`compose_service`, `docker_ops`) with the compose registry behind the locked JSON store —
  internal refactor, no API or behaviour change (#27).

## [2.57.0] - 2026-12-20
### Added
- Firewall & Access Control: a new **Docker subnet access** panel on the UFW tab lists and lets
  the operator edit the TCP ports the host's own Docker bridge subnets may reach, with add/remove
  and a confirmation dialog (`GET`/`PUT /api/security/docker-ports`) (#28).

### Changed
- Security: the `ethos-docker` firewall allowance is narrowed from *all ports* to a documented
  port list (default **22, 445, 9000/tcp**) — one rule per (subnet, port) instead of a blanket
  subnet allow, so a compromised container can no longer reach every admin-only host port.
  Legacy all-ports rules are migrated automatically on the next reconcile (#28).

## [2.56.102] - 2026-12-20
### Changed
- Internal: the File Manager router slim-down finished — the archive-extract
  endpoint moved to a dedicated `routers/files_extract.py` module and the listing
  metadata helpers to `services/files_service.py`; `routers/files.py` is now under
  500 lines (behavior identical — same routes, same responses); part of the
  files.py slim-down series (#204, parent #23).

## [2.56.101] - 2026-12-20
### Changed
- Internal: the File Manager upload endpoint (`POST /api/files/upload`) moved
  from `routers/files.py` to a dedicated `routers/files_upload.py` module
  (behavior identical — quota guard, 507 free-space check and cancelled-upload
  `.part` cleanup unchanged); part of the files.py slim-down series (#198,
  parent #23).

## [2.56.100] - 2026-12-20
### Changed
- Internal: the media/thumbnail endpoints (`/thumbnail`, `/video-thumbnail`,
  `/video-cover`, `/warm-thumbnails`) moved from `routers/files.py` to a
  dedicated `routers/files_media.py` module (behavior identical); part of the
  files.py slim-down series (#199, parent #23).

## [2.56.99] - 2026-12-20
### Changed
- Internal: the File Manager search endpoints (`/search`, `/search-roots`,
  `/universal-search`) moved from `routers/files.py` to a dedicated
  `routers/files_search.py` module (behavior identical); part of the
  files.py slim-down series (#200, parent #23).

## [2.56.98] - 2026-12-20
### Changed
- Internal: the File Manager trash endpoints moved from `routers/files.py` to a
dedicated `routers/files_trash.py` module (behavior identical); part of the
files.py slim-down series (#201, parent #23).

## [2.56.97] - 2026-12-20
### Fixed
- Settings: notification-delivery and DDNS selects plus the delivery-source
  checkboxes now carry accessible names (screen-reader labels) (#205).
- CI: the cheap gate (`scripts/ci_fast.sh`) is green again — the shutdown-guard
  list tracks the video transcode service, the videos models module defines its
  ethos logger, and the card-shell guard no longer flags the TOTP QR plate
  (e3b91f1).

## [2.56.96] - 2026-12-20
### Changed
- Files: transcode endpoints (status/stream/start) moved out of the files
  router into a dedicated `files_transcode` module (part of the files.py
  split, #202). No behaviour change, API responses are identical.

## [2.56.95] - 2026-12-20
### Changed
- Files: favorites endpoints and their store moved out of the files router
  into a dedicated `files_favorites` module (part of the files.py split,
  #203). No behaviour change, API responses are identical.

## [2.56.94] - 2026-12-20
### Changed
- Videos: the router was thinned below 450 lines — config/resume/My List
  stores, HLS session startup, render queueing and the downloads/subtitles/
  metadata endpoints moved into dedicated service and sub-router modules.
  No behaviour change, API responses are identical (#197).

## [2.56.93] - 2026-12-20
### Changed
- Videos: the library walk, ffprobe metadata cache and thumbnail pipeline
  moved out of the router into a dedicated `services/video_library.py` —
  playback behaviour and API responses are identical (#195).

## [2.56.92] - 2026-12-20
### Changed
- Videos: transcode streaming moved into a dedicated service shared with the
  Files transcode layer — playback behaviour and API responses are identical,
  dead compatibility wrappers removed (#196).

## [2.56.91] - 2026-12-20
### Changed
- Gallery: the router was thinned below 500 lines — private-section and
  read-data handlers moved into sub-router modules, albums / Photos-ML /
  media-ops logic into dedicated services. No behaviour change, API
  responses are identical (#194).
### Fixed
- Logging: DDNS service logger name now matches its module path (guard
  test green again).

## [2.56.90] - 2026-12-20
### Changed
- Gallery: item filtering/sorting and the facet computations (timeline,
  calendar, map, camera chips) moved into a dedicated service module —
  no behaviour change, API responses are identical (4f841d9).

## [2.56.89] - 2026-12-20
### Changed
- Gallery: the media index (SQLite schema, EXIF extraction, incremental
  rescan) moved into a dedicated service module — no behaviour change,
  library scans stay exactly as fast as before (c36c4d1).

## [2.56.88] - 2026-12-20

### Added

- Remote access: built-in DDNS updater — Settings → Remote keeps a DNS record
  pointed at the current public IP (custom update URL, DuckDNS, No-IP, Dynv6);
  the token/password is stored encrypted, updates run on a schedule and the
  last result plus recent attempts are shown in the UI (#146).

## [2.56.87] - 2026-12-20

### Fixed

- Code Editor: a merge in progress can now be committed even when no file is
  staged — resolving a conflict entirely to the current branch ("Accept Ours"
  where the resolution equals HEAD) no longer dead-ends at "Nothing staged to
  commit"; git records the merge commit from MERGE_HEAD (#191).

## [2.56.86] - 2026-12-20

### Added

- Code Editor API: Source Control can now amend the previous commit (`POST
  /api/editor/git/commit` with `amend`, message reuse or reword) and rebase the
  current branch (`POST /api/editor/git/rebase` onto a branch, `/git/rebase/abort`
  on conflict); `/git/status` reports `rebase_in_progress` (#190).

## [2.56.85] - 2026-12-20

### Added

- Alerts: off-device notification delivery — Settings → Alerts (admin) configures
  an SMTP server and a Telegram/Discord/generic webhook, picks which event sources
  are forwarded (e.g. backup jobs, firewall), sends test messages per channel and
  shows the last delivery attempts with error detail; failed deliveries also land
  in the Logs viewer (#140).

## [2.56.84] - 2026-12-20

### Added

- Security: active sessions management — Settings → Security now lists every
  device signed in with your account (browser/OS label, last seen) and lets you
  revoke a single session immediately; that device must sign in again. Password
  changes and API-key rotation still revoke everything at once.

## [2.56.83] - 2026-12-20

### Added

- Security: optional TOTP two-factor authentication — enable it from Settings →
  Security (QR + secret, 8 single-use recovery codes shown once); with it on,
  sign-in also asks for a current authenticator code and wrong codes are
  rate-limited like wrong passwords (#188).

## [2.56.82] - 2026-12-19

### Added
- **Settings: multiple API keys** — the Security section now manages named API keys: create a key
  (its value is shown exactly once), see the list with status and a last-4 hint, and revoke any key
  (it stops working immediately with 401). Existing single-key clients (EthOS Photos/Moments Android
  apps) keep working — the legacy key is migrated as a regular "Default" key (#189).

## [2.56.81] - 2026-12-19

### Added
- **Settings: Groups management** — admins get a new Groups section in Settings to list Linux groups,
  create and delete them, and add/remove members; changes land in `/etc/group` immediately via the
  root helper, no restart. The section is hidden from non-admin accounts (#184).

## [2.56.80] - 2026-12-19

### Added
- **Power: low-power auto-shutdown policy** — Settings → Power now lets an admin configure a UPS-driven
  graceful shutdown (battery/load thresholds, grace delay, shutdown or reboot action) with a safe
  dry-run mode that evaluates and reports the decision without powering off; a background checker
  consumes the read-only NUT status from the UPS card (#181).

## [2.56.79] - 2026-12-19

### Fixed
- **Accessibility: named controls** — the Storage snapshot volume select and the WoL schedule "Enabled"
  checkbox now carry accessible names, so screen readers announce them (#186).

## [2.56.78] - 2026-12-19

### Fixed
- **Logs: consistent source names** — the Audit, Power Scheduling, RAID and UPS services now report
  under their full module names (`ethos-nas.services.<module>_service`), so filtering the log viewer
  by module works for them like every other service (#185).

## [2.56.77] - 2026-12-19

### Added
- **Sharing: effective per-user permissions** — every outgoing share now has an **Access** button that
  opens a live report of who can actually reach the resource (owner, recipients or all accounts) with a
  read-only/none state and reason; recipient changes keep taking effect immediately (#182).

## [2.56.76] - 2026-12-19

### Added

- **Linux group management (API)** — admins can create/delete groups and add/remove members through
  the new `/api/groups` endpoints; changes go through the root helper and land in `/etc/group`
  immediately. Reserved/system groups (gid < 1000) are refused for mutation (#183).

## [2.56.75] - 2026-12-19

### Added

- **RAID status panel (SMART app)** — mdadm arrays are now listed above the disk grid: array state
  (active/degraded/inactive), level, size and per-member role (active/spare/faulty) parsed from
  `/proc/mdstat` without root. Shows a graceful empty state when no md arrays exist (#143).

## [2.56.74] - 2026-12-19

### Added

- **Snapshot browser (btrfs/zfs)** — new Storage → Snapshots tab: lists snapshots of every mounted
  btrfs/zfs volume with create time and type, file-level restore preview with byte-progress through
  the shared task center, and rollback behind an explicit confirmation. Rollbacks are audited in the
  audit log and refused on anything that is not a mounted btrfs/zfs volume (#144).

## [2.56.73] - 2026-12-19

### Added

- **UPS status card** (System Overview, admin-only): read-only NUT visibility — battery %, load,
  runtime and a human status label (On line / Charging / On battery / …) from `GET /api/system/ups`.
  When no NUT device is configured (or the client is not installed) the card shows a clean empty
  state instead of an error. EthOS detects the UPS; it never installs or configures NUT. (#179)

## [2.56.72] - 2026-12-19

### Added

- **Power & Wake-on-LAN** (Settings → Power, admin-only): persisted power entries — name, MAC,
  optional IP and optional `HH:MM` schedule — managed through a new `/api/power` CRUD API backed by
  a versioned store, so they survive restarts. "Send now" fires the WoL magic packet immediately
  (UDP broadcast + optional directed send) and reports the outcome through the notification center.
  (#180)

## [2.56.71] - 2026-12-19

### Added

- **Audit Log app** (admin-only): a unified security trail — who logged in or failed to log in,
  deleted files (hard delete + trash purge) and changed sharing (create/update/revoke) — with
  user/action/text filters, a 5000-event / 90-day retention window and `GET /api/audit`.
  Replaces the old ad-hoc `deletion_log.json`. (#147)

## [2.56.70] - 2026-12-19

### Added

- Photos: **sharpness index + blurry filter** (API side of the "find blurry photos" feature) — the gallery index
  stores a per-photo `sharpness` score and `GET /api/gallery/items` returns it; the new `?blurry=1` filter lists
  low-sharpness photos within the current scope. An on-demand analysis pass (`POST /api/gallery/sharpness-scan`)
  scores library photos through the Photos ML engine, persists scores across rescans and reports progress via
  `/rescan-status`; without the engine package installed it degrades gracefully (no errors, empty blurry results).
  The Photos app filter/selection UI ships with the `ethos-photos` package update.

## [2.56.69] - 2026-12-19

### Added

- Downloads: **per-task request headers** — `POST /api/downloads/tasks` accepts an optional `headers` object
  (allowlist: `Referer`, `Cookie`, `Authorization`, `User-Agent`) that the built-in HTTP engine sends with every
  attempt, including retries and mirror failover. Values are kept in memory only — never written to the task
  store, API responses or logs (#167).
- Downloads: **redirect SSRF guard** — every redirect hop of a download is re-resolved and refused when it points
  at a private/loopback/link-local address (non-admin tasks fail with a readable error instead of connecting);
  redirect chains are capped at 10 hops. Admins keep LAN sources (#167).
- Downloads: **RFC 5987 `filename*=`** — `Content-Disposition: filename*=UTF-8''…` headers are now percent-decoded
  through their declared charset when naming a download (probe and engine agree on one parser) (#167).

## [2.56.68] - 2026-12-19

### Added

- Downloads: **dynamic hoster list** — download routing now refreshes the known file-host domains from
  AllDebrid (`/v4/hosts/domains`) and tb7.pl instead of relying only on frozen tables, cached in a
  json_store with a 6 h TTL (5 min after a failed fetch). Admins can add `custom_hosters` domains in the
  download config. Routing reads the cache only — a provider outage falls back to the previous behaviour,
  and unknown premium hosters are no longer mistaken for direct downloads (#175).

## [2.56.67] - 2026-12-19

### Added

- Downloads: **„Test link” probe** — `POST /api/downloads/tasks/probe` checks a pasted URL before it
  becomes a task and reports the file size, name and content type, plus whether the host is a known
  premium hoster needing a provider account. The probe is SSRF-guarded like real downloads (private/
  loopback targets rejected, redirect hops re-checked), rate-limited per user, and answers readable
  errors for dead links (#176).

## [2.56.66] - 2026-12-19

### Fixed

- Downloads: **plain direct links** (e.g. a `.dmg` from a software mirror) download through the
  built-in engine again when an “unlocks any host” debrid account (AllDebrid) is configured.
  Before, `source=auto` routed every URL through the debrid provider, which rejected plain links
  with “host not supported” after retries (#174). Premium file-host pages still route through the
  link providers, and pinning a provider in the source picker remains an escape hatch.

## [2.56.65] - 2026-12-19

### Added

- Downloads: **FTP/FTPS links** — `ftp://` and `ftps://` URLs now download through the built-in
  engine (size via SIZE, resume via REST with a clean-restart fallback, speed limits, pause/cancel,
  `.part` + atomic finalize). Anonymous access only (URLs with embedded credentials are rejected);
  FTP always uses the built-in engine — link providers and the streaming engine answer a readable
  400. The private-network guard covers FTP like HTTP, and a malicious PASV/EPSV response can never
  redirect the data channel to an internal address.

## [2.56.64] - 2026-12-18

### Added

- Downloads: a new **Local torrent engine** provider — magnet and `.torrent` downloads now work
  without any debrid account. Set the torrent provider to “Local torrent engine” (the Torrent
  Engine package must be installed in Packages); files download directly onto the NAS with live
  progress, per-file list, pause/resume/cancel and speed reporting. Without the package the
  download answers with a clear install hint (503) instead of failing silently.

## [2.56.63] - 2026-12-18

### Added

- Downloads: streaming links (YouTube and other yt-dlp sites, HLS `.m3u8` / DASH `.mpd`
  playlists) now route through the Download Engine package instead of being saved as a web
  page or playlist. `source=engine:<id>` pins the engine explicitly; with the package
  installed, streaming URLs are detected automatically — a resolvable direct URL becomes a
  normal download, otherwise the engine downloads it and progress is synced live. Without
  the package an explicit engine source answers with a clear install hint (503), and
  auto-detection keeps the previous behaviour.

## [2.56.62] - 2026-12-18

### Fixed

- Packages: uninstalling with “delete package data” can no longer delete a folder that holds your own
  files. Data folders now carry an EthOS ownership marker; picking an existing non-empty folder that
  no EthOS package created is refused, and an unmarked folder survives `remove_data` with a warning
  naming its exact path (the 2026-12-18 DLNA incident, #173).

## [2.56.61] - 2026-12-18

### Added

- Downloads: each task can choose its source — `auto` (default), `direct` (plain URL download), or a
  pinned link/torrent provider from Settings — with clear errors for unknown, unconfigured or
  incompatible providers (#165).

### Fixed

- PWA: standalone apps (Notes, Videos, Music, Books, Terminal) now precache their full module graph
  for offline boot — missing `shell-variant.js` and `terminal-paste-image.js` left Books stuck before
  it rendered. A new asset guard checks every standalone PWA entry point stays precached (#163).

## [2.56.60] - 2026-12-18

### Added

- Videos: the playback quality preset (720p / 1080p / Source) is now saved per user and applied
  automatically — pick it once in the player and every playback session on every device uses it,
  without the player having to send an explicit quality parameter. Missing or invalid values fall
  back to `balanced` (#161).

## [2.56.59] - 2026-12-18

### Added

- Videos: subtitle auto-fetch — when a video has no sibling `.srt`/`.vtt` file, the player offers
  "Fetch subtitles…" and searches OpenSubtitles (`GET /api/videos/subtitles/search`,
  `POST /api/videos/subtitles/fetch`). Fetched subtitles are converted to WebVTT, cached on the NAS
  under `<DATA_DIR>/subtitles/` and stored with the offline download row so they survive offline
  playback. Requires an optional `ETHOS_SUBTITLE_API_KEY`; without it the endpoints answer 503 and
  sibling subtitles keep working as before (d58d46a, #160).

## [2.56.58] - 2026-12-18

### Added

- Photos: AI tag suggestions — `GET /api/gallery/tags?path=...` returns suggested tags for one photo
  (Photos ML engine over loopback, cached per user so repeat lookups never touch the engine), and
  `GET /api/gallery/items?tag=...` filters the library by a tag. Private/encrypted items are never
  exposed or searchable through tags (#159).

## [2.56.57] - 2026-12-18

### Added

- Photos: `GET /api/gallery/faces` — face clusters from the Photos ML engine package, merged with
  user-given names; `POST /api/gallery/faces/name` names/renames a cluster (per-user persistence,
  survives rescans and restarts). Private/encrypted items are never included and an unreachable
  engine degrades gracefully to an empty list (#157).

## [2.56.56] - 2026-12-18

### Added

- Photos: `GET /api/gallery/geo` — bounded list of geo-tagged items (path, thumbnail URL,
  taken date, lat/lon) for the map view, straight from the existing index; private and
  encrypted items are never included (#158).

## [2.56.55] - 2026-12-18

### Added

- Files: list view shows Owner and permission columns per item (#45).
- Files: folder Properties has a "Calculate folder size" button that computes the real byte size
  on demand (`GET /api/files/stat?dir_size=1`, capped at 20 000 entries with a partial flag).
- Files: undo for the last move/rename — context menu ("Undo last move/rename") or Ctrl+Z;
  `POST /api/files/undo` restores up to 5 recent operations per user and refuses stale ones.

## [2.56.54] - 2026-12-17

### Added

- Configurable recycle-bin retention (#155): admins set how long trashed items are kept (days) in
  Settings → Maintenance, next to the "Clean now" button. The policy persists across restarts and the
  retention sweeper honors it; without an override the server-environment default still applies.
  Invalid values are rejected with a clear error (`GET/PUT /api/system/retention/policy`, admin).

## [2.56.53] - 2026-12-17

### Added

- Per-user storage quotas (#156): admins set a disk limit per account in Settings → Users (GiB, 0 =
  unlimited); uploads, chunked writes and copies/moves that would exceed the limit are refused with a
  clear message (HTTP 413). Usage accounting covers the home directory plus the recycle bin. The new
  Storage → Users section shows per-account usage with quota progress bars; `GET /api/users/usage`
  exposes the same data for admins.

## [2.56.52] - 2026-12-17

### Added

- Mobile shell variant: below 768 px (or when forced) apps open as a card grid instead of floating
  windows — one card per app, tap to focus, × to close; the choice persists per device and is
  switchable in Settings → Appearance → Small-screen shell (Auto / Card grid / Classic windows).
  The desktop window shell above the breakpoint is unchanged (#152).

## [2.56.51] - 2026-12-17

### Added

- Package repository key rotation: `ethos-pack rotate` generates a fresh signing key, re-signs the
  catalog index and refreshes the distributable public half (`repo.pub`); the full runbook —
  distribute, revoke, verify — is documented in `docs/packages.md` (#153).

### Changed

- Package sources: replacing a source's pinned key or trust now evicts its cached catalog index at
  once, so a rotated or revoked key takes effect immediately instead of after the cache TTL; the
  source `key_id` fingerprint is recomputed on rotation (#153).

## [2.56.50] - 2026-12-17

### Changed

- Books app (`/books`): all user-visible UI copy is now English — login, library, player, reader,
  downloads and settings labels match the rest of EthOS; downloaded book content is unchanged (#130).

## [2.56.49] - 2026-12-17

### Added

- Process Manager: admins can terminate processes owned by other accounts (operator sessions,
  root daemons) through a narrow root helper (`ethos-process-kill`, provisioned with an
  argument-free sudoers rule); the existing same-user kill path is unchanged (#138).

### Fixed

- Process Manager: the Details panel now opens above the process table instead of below the
  whole 100+ row list where it looked like clicking Details did nothing (#139).

## [2.56.48] - 2026-12-17

### Added

- Desktop topbar: live host CPU %, RAM % and uptime chip that opens the Process Manager
  (admin-only) (#137).

## [2.56.47] - 2026-12-17

### Added

- Terminal PWA: multiple tabs, each with its own shell session persisted in tmux and restored
  after a reload; a terminal-native login prompt — type the Linux login and password directly in
  the terminal (new tabs start at `login:`; failed logins retry, no separate login form); live
  zsh-style suggestions while typing (folder/file paths from the tab's current directory, command
  names from `PATH` and builtins, and recent commands from per-account history kept server-side);
  tapping a suggestion inserts it into the prompt (#133, #134, #135, #136).

### Changed

- Terminal PWA: the target dropdown, shell-login card and stored shell password are gone — the
  terminal itself handles login, and the desktop app keeps its target picker (#133, #135).

## [2.56.46] - 2026-12-17

### Changed

- Music PWA: the whole interface is now in English, like the rest of EthOS — menus, buttons,
  settings, dialogs and toasts no longer mix Polish copy with English; the liked playlist shows
  as “Liked tracks”, matching the Music package (#131).

## [2.56.45] - 2026-12-17

### Fixed

- Logs: streaming container logs no longer occupies the default worker pool — each container view used
  to hold a `ThreadPoolExecutor` thread even after closing the viewer, which could block PAM login and
  the UI restart after a few containers. Container logs now run as async `docker logs` subprocesses and
  stop on WebSocket disconnect; the restart cleanup wait is bounded so `os.execv` still runs if the
  pool is busy (#128).

## [2.56.44] - 2026-12-17

### Added

- Terminal image paste: dropping image files onto a terminal now uploads them (drag & drop in the web
  Terminal, the Terminal PWA and the Code Editor's terminal panel), several images pasted at once become
  several paths in the prompt, and the phone Terminal PWA gains a “Paste image” menu button that reads
  the clipboard directly (#74).

### Changed

- Terminal: pasted image paths containing spaces or shell metacharacters are quoted automatically, so
  they land as one command word instead of half-executing; the Code Editor terminal panel ships the same
  contract (package `ethos-editor` 1.3.0) (#74).
- Terminal: pasted image files no longer accumulate forever — every upload is recorded in a registry and
  files older than 24 h are removed at startup and periodically afterwards (#74).

## [2.56.43] - 2026-12-16

### Added

- Phone layout: app windows open full-screen (no drag/resize chrome), the Files sidebar becomes an
  off-canvas drawer (hamburger + backdrop), items open with a single tap and a long-press raises the
  context menu — the shell is usable on a phone without a mouse (#35).

## [2.56.42] - 2026-12-15

### Fixed
- System Overview: failed systemd units are listed by their real unit names (e.g. `smartmontools.service`) instead of `●` dots — the health monitor now strips systemd's status glyph and ANSI colors from `systemctl --failed` output, and unit descriptions no longer carry a shifted-in leading "failed" (#121).

## [2.56.41] - 2026-12-15

### Changed
- Stability: eight fire-and-forget background tasks (download auto-extract scheduling, download schedule pumps and retries, gallery rescans) now run through the tracked task registry — they are drained gracefully on shutdown instead of being killed mid-flight, and their exceptions are logged instead of vanishing (#117).

## [2.56.40] - 2026-12-15

### Removed
- Login: deleted the dead `apps/login.js` module (imported nowhere) and the `.login-*` CSS rules no live element matches — the live login overlay in `index.html` is untouched; removes the two-implementations maintenance trap (#92).

## [2.56.39] - 2026-12-15

### Fixed
- Firewall & Access Control → Failed Logins: the time-range and "Load 50 more" toggles now refresh in place — no skeleton flash, rendered rows persist during the refresh and exactly one fetch fires per toggle (#87).
- Cron: the installer now grants the service user `crontab` group membership, so saving, toggling and deleting jobs no longer fails with "Failed to write crontab" on fresh installs; existing installs repair with `sudo usermod -aG crontab ethos-nas && sudo systemctl restart ethos-nas` (#88).

## [2.56.38] - 2026-12-15

### Fixed
- Cron: the app no longer appears for non-admin accounts — opening it from the drawer used to land on a dead permission-error window (#89).
- Cron: the jobs-table loading skeleton now spans all six columns, so the loader covers the full table width while jobs load (#90).

## [2.56.37] - 2026-12-15

### Fixed
- Files: non-admin accounts now open directly in their own home directory instead of hitting a permission error on `/` — the Root shortcut is hidden, and the first listing resolves via `/api/files/search-roots` with a JWT-home fallback (#91).

## [2.56.36] - 2026-12-15

### Fixed
- Settings → Updates no longer hides an available release when the checkout has been pulled ahead of the running process: the running version, commit sha and build are captured at startup instead of read live from git (#112).

## [2.56.35] - 2026-12-15

### Fixed
- Login overlay: the static markup no longer hardcodes dark-only colors — title, inputs and error text
  now come from theme tokens, so the default (light) theme is readable instead of white-on-white
  (1.0:1 → AA); dark theme unchanged (#93).

## [2.56.34] - 2026-12-15

### Fixed
- Logs app: the Pause button and the Live checkbox now share one render path (`_setLive`), so they can
  never drift out of sync — pausing unchecks Live, re-ticking Live restores the Pause label (#94).

## [2.56.33] - 2026-12-15

### Fixed
- Logs app: the live stream no longer force-scrolls to the bottom on every appended line — scrolling
  up during an active stream keeps your position; auto-scroll still works when you are at the bottom
  (#95).

## [2.56.32] - 2026-12-15

### Fixed
- Logs journal sources (`/api/logs/journal`, `/ws/logs/journal`) no longer return a bare 500 when the
  service user lacks direct journal access: they escalate via `sudo -n` (the same NOPASSWD rule the
  access-control service already uses) and report a documented error detail instead (#96).

## [2.56.31] - 2026-12-15

### Fixed
- Logs app feedback: the status pill now reflects real state after every load (never stuck on
  "Loading…"), Export with zero rows shows a Notification Center toast instead of a silent no-op,
  and a failed Clear logs through the app logger and surfaces the error to the user (#97).

## [2.56.30] - 2026-12-15

### Fixed
- Network throughput window: the default (now 30 min) is one of the selectable buttons, so exactly
  one window button is highlighted on first load and matches the data actually fetched (#98).

## [2.56.29] - 2026-12-15

### Fixed
- Network app surfaces failures instead of hiding them: the interfaces error state wires a working
  Retry button (re-runs the load in place), and a throughput history failure leaves a visible
  "history unavailable" hint on the chart card instead of a silently stale canvas (#99).

## [2.56.28] - 2026-12-15

### Fixed
- System Overview no longer paints stale values in silence: every fetch path logs through the
  event log, and after three consecutive backend failures the status pill flips to
  "Stale · backend unreachable" — one successful fetch restores it (#100).

## [2.56.27] - 2026-12-15

### Fixed
- Process Manager sorting works on every column again: `GET /api/processes` accepts an explicit
  `order=asc|desc` (default desc) and the app passes the toggle direction through, so clicking a
  server-side header (CPU / RAM / PID / Process) twice actually re-orders the rows instead of only
  flipping the arrow (#101).

## [2.56.26] - 2026-12-14

### Fixed
- Music discovery covers render again: podcast/radio artwork arrives as remote CDN URLs, which the
  strict CSP blocked in every `<img>`. The URLs are now rewritten to the same-origin
  `/api/music/thumb` relay, and dead or mislabeled upstreams degrade to a neutral placeholder tile
  instead of a console error (#109).

## [2.56.25] - 2026-12-14

### Fixed
- Live connections now survive a network drop: the notification bell, live stats, file events and
  log streams send heartbeats and reconnect as soon as the network returns — previously a black-hole
  drop (Wi-Fi loss) left them half-open forever until a full page reload (#105).

## [2.56.24] - 2026-12-14

### Fixed
- Watch-folder dedupe caches now evict oldest-first (FIFO) instead of in hash order — a plain
  `set` iterates in per-process randomised order, so the bounded "seen/failed" buckets could drop
  a just-added entry while older ones survived (#104).

## [2.56.23] - 2026-12-14

### Security
- Process Manager is now admin-only: `GET /api/processes` had no admin check, so any authenticated
  account could read the full process table including command lines (argv can carry secrets). The app
  is hidden from non-admins on the desktop, and the kill affordances render only for admins (#102).

## [2.56.22] - 2026-12-14

### Fixed
- Desktop shell never resolved the `--ui-task-*` progress tokens — they were defined only in
  `tokens.css`, which the PWA pages load but desktop `index.html` does not, so since v2.56.21 the
  progress bar gradients rendered transparent and task error text inherited the body colour.
  The desktop token block now defines them (identical values to the pre-tokenisation CSS, plus the
  light-theme AA error colour) (#86).
- Access Control error states had no working Retry — `errorState` renders a retry button but the
  section loaders never wired it; both Security and Intrusions error paths now re-run their loader
  on Retry (#84).
- Switching the intrusion time range or the “External only” filter re-mounted the whole section
  (skeleton flash + double fetch); it now refreshes in place with exactly one fetch, and the Live
  toggle no longer double-fetches when switching polling on (#85).
- Task error text in the light theme: `--ui-task-error-text` #fca5a5 → #b91c1c — 6.47:1 on panel
  background (WCAG AA); dark theme unchanged at 9.35:1 (#83).

## [2.56.21] - 2026-12-14

### Changed
- WCAG AA contrast in light theme: status pills `--ui-ok` #15803d → #166534 and `--ui-warn`
  #b45309 → #92400e (both measured ~4.46–4.47:1, now ≥ 4.5:1 on panel backgrounds). The
  notification bell badge and unread header count use a new `--notif-badge-bg` token (#dc2626 in
  both themes — 4.83:1 with white text) instead of inheriting the light error color. (#78 #79 #82)

### Internal
- Progress component colors moved to `--ui-task-*` tokens in `tokens.css` — no visual change;
  the light-theme AA fix for `--ui-task-error-text` is deferred (#80, #83).

## [2.56.20] - 2026-12-13

### Changed
- The package proxy only ever forwards to a package on `127.0.0.1` over `http`: a target that is not
  an `http`/`https` URL is refused with a clear `500` instead of reaching `urllib` (which would
  happily open `file://`). Conditional `GET` reads the `If-None-Match` header once, and orphan data
  deletion logs a failed `rmtree` instead of swallowing it.

### Added
- The Editor package (`ethos-editor` 1.1.0) ships an AI chat dock — provider picker, model
  discovery, streamed answers, code blocks with Copy/Insert and conversation history — served by a
  stdlib-only loopback service on port 8107 through the package proxy.

## [2.56.19] - 2026-12-13

### Added
- The package proxy relays Server-Sent Events unbuffered: a request with `Accept: text/event-stream`
  now reaches the browser frame by frame (tokens, log lines, progress) instead of arriving in one
  piece when the package service is done. Every other request keeps the buffered JSON contract.
  Guarded by `tests/test_package_proxy_stream.py`.

## [2.56.18] - 2026-12-13

### Changed
- Internal cleanup with no behaviour change: `ruff format` applied to the backend services and tests
  touched by the last fixes (`package_installer`, `package_jobs`, `retention_service` and their tests,
  plus `scripts/ci_fast.sh` indentation). Verified by AST comparison — every file parses to the same
  tree before and after.

### Fixed
- Docs: the QA VM sync recipe (`docs/vm-testing.md`) fed the sudo password and the script to the same
  stdin stream, so the guest received the script as a password and was never updated. The password is
  now the first line and the script follows it through a pipe.

## [2.56.17] - 2026-12-13

### Fixed
- Terminal: clipboard image paste now actually reaches the backend in the
  desktop Terminal app and the `/terminal` PWA. The `paste` listener was
  registered in the bubble phase, but xterm.js calls `ev.stopPropagation()` in
  its own handler on the helper textarea, so a pasted screenshot never fired it
  and `/api/terminal/paste-image` was never called (the upload path was dead
  code). The listener now runs in the capture phase. A clipboard that carries
  text *and* an image no longer skips the image.
- Code editor: the embedded terminal (bottom panel) accepts pasted images too —
  uploads them and types the returned path into the prompt (`ethos-editor`
  1.0.3).

## [2.56.16] - 2026-12-13

### Fixed
- Packages: image pulls now run as their own install step with a longer,
  configurable timeout (`ETHOS_PACKAGE_PULL_TIMEOUT`, default 900 s) and one
  retry — big images or a slow registry link no longer fail cold installs
  inside the shared service-start timeout; pull failures report a clear,
  actionable message distinct from service-start failures (#52).

## [2.56.15] - 2026-12-13

### Fixed
- Windows: cascaded windows no longer open partially off-screen — the placement
  clamp now accounts for the real window width (up to 1100 px), so every window
  stays fully inside the viewport at any desktop size (#50).

## [2.56.14] - 2026-12-12

### Fixed
- Config: a bad numeric environment value (empty string, garbage, negative
  or zero interval, percentage outside 0–100) no longer crashes the service
  at import time — every setting now falls back to its documented default
  and logs a WARNING naming the variable, so one typo in `.env` or the unit
  file can no longer take the whole NAS down (#19).

## [2.56.13] - 2026-12-12

### Fixed
- Files: closing a race in the cancelled-upload cleanup — the `.part`
  orphan is now removed only after the in-flight append worker thread has
  finished, so a cancelled upload can no longer leave the partial file
  behind (the thread used to recreate it right after removal) (#17).

## [2.56.12] - 2026-12-12

### Fixed
- Files: a cancelled or interrupted upload no longer leaves an orphan
  `*.part` file next to the destination — the partial file is removed as the
  transfer is aborted, and the retention sweep now also reaps stale `*.part`
  orphans (older than 24 h) left behind by older versions (#17).

## [2.56.11] - 2026-12-12

### Fixed
- Taskbar: clicking an item now focuses (or minimizes) that item's own window.
  Previously, with several windows open, every taskbar icon controlled the
  last-opened window — the others could not be reached from the taskbar (#6).

## [2.56.10] - 2026-12-11

### Fixed
- Terminal (desktop app and `/terminal` PWA): a selection made immediately
  after the session starts no longer silently fails to copy. The tmux server
  is created asynchronously, so the one-shot `set-clipboard on` could be sent
  before the server existed and was lost; it is now retried until the server
  accepts it (bounded retries, never blocks the session start).

## [2.56.9] - 2026-12-11

### Fixed
- Terminal (desktop app and `/terminal` PWA): selecting text inside a running
  program — e.g. pi's mouse-selection copy, which flashes "Copied!" — now
  actually reaches the browser clipboard. Those programs write the OSC 52
  escape sequence that xterm.js ignores; a new stream tap decodes it (including
  sequences split across WebSocket chunks) and copies the text, with an
  `execCommand` fallback for plain-HTTP LAN where `navigator.clipboard` is
  unavailable.

## [2.56.8] - 2026-12-11

### Fixed
- Docker Manager: Prune now actually removes unused images and volumes. The
  engine API only accepts prune *filters*, but EthOS sent an ignored `all`
  query parameter — image pruning always ran dangling-only, so tagged-but-unused
  images (the bulk of reclaimable disk space) were never removed. Volume prune
  had the same bug. Image pulls also report whether the registry actually moved
  (`updated` / `up to date`), which the Docker Manager package uses for its new
  Update action.

## [2.56.7] - 2026-12-11

### Fixed
- Terminal: sessions no longer die when the server restarts. The terminal now
  runs inside a dedicated tmux server (`ethos-terminal.service`) in its own
  systemd unit, so running commands, scrollback and shell state survive
  restarts and deploys — reconnecting reattaches to the same session. Existing
  machines pick this up by re-running `setup_scripts/setup_service.sh` once;
  new installs get tmux and the unit automatically.

## [2.56.6] - 2026-12-10

### Fixed
- Packages: window headers and taskbar icons load again for ethos-packages
  apps (Code Editor, Kanban Board, …). Two leaks kept raw
  `raw.githubusercontent.com` URLs in the shell after the v2.56.4 icon proxy:
  `GET /api/packages/<id>` returned the un-rewritten record, and the window
  manager only accepted absolute http(s) URLs. The API now proxies that
  endpoint's `icon_url` too, and the shell routes any leaked GitHub-raw URL
  through `/api/packages/icon` itself — icons never depend on an external
  origin again.

## [2.56.5] - 2026-12-10

### Fixed
- Packages: native package UIs load again. The Content-Security-Policy from
  v2.56.3 did not allow `blob:` in `script-src`, so the dynamic
  `import()` of package UI modules (loaded as object URLs) failed with
  "Failed to fetch dynamically imported module: blob:…" and windows/ribbons
  showed "Nie udało się załadować UI pakietu". `script-src` now includes
  `blob:`; no other source is allowed.

## [2.56.4] - 2026-12-10

### Fixed
- Packages: icons load again. The new Content-Security-Policy (v2.56.3) blocked
  package icons hosted on `raw.githubusercontent.com`, so desktop, App Drawer
  and the Packages store showed no artwork. Icons are now proxied through
  `GET /api/packages/icon` (allow-listed HTTPS hosts, disk-cached, served
  same-origin) — the strict CSP stays intact and nothing external is loaded
  by the browser anymore.

## [2.56.3] - 2026-12-10

### Security
- The web UI no longer loads anything from the internet: Tailwind, CodeMirror,
  marked and DOMPurify are vendored under `/static/vendor/` with a SHA-256
  manifest (`MANIFEST.sha256`). The interface now works fully offline/LAN-only
  and a compromised or hijacked CDN can no longer inject script into your session.
- Every response now carries security headers: `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: same-origin` (stops token leakage via Referer),
  `X-Frame-Options: SAMEORIGIN` and a Content-Security-Policy (`default-src
  'self'`, no remote objects, same-origin framing only; package UIs on their
  loopback ports stay allowed). Inline scripts/styles remain permitted until the
  design system is extracted from `index.html` (tracked separately).
- Development mode CORS no longer uses a wildcard origin — loopback origins on
  any port are matched by regex instead, so even dev never opens credentialed
  cross-origin responses to arbitrary websites.

## [2.56.2] - 2026-12-10

### Security
- Sessions can now be revoked: changing your password or regenerating your API
  key invalidates every previously issued token (other devices must log in
  again). No session database — a per-account epoch counter inside the JWT.
- Login now sets a named `ethos_token` session cookie (HttpOnly, SameSite=Lax)
  so browser navigations authenticate without putting the token in a URL; the
  middleware matches it by name instead of sniffing any `eyJ…` cookie value.
- Logging out (desktop shell and the Notes/Music/Books/Terminal apps) now also
  clears the server-side session cookie — a “logged out” browser can no longer
  ride along on a stale cookie. New `POST /api/auth/logout` endpoint.

## [2.56.1] - 2026-12-10

### Security
- Login: request-time brute-force throttle (10 failed attempts per address / 5 per
  username per 10 minutes → HTTP 429); PAM verification now runs on a worker
  thread, so a login burst can no longer stall the whole server.
- Health monitor configuration and Docker list endpoints (containers, images,
  volumes, compose projects, engine status) now require the admin role — a
  non-admin account can no longer silence NAS alerting or enumerate host workloads.
- File Manager live events are delivered only to the account that performed the
  operation — other accounts no longer receive their paths and file names.
- Uploads are refused with HTTP 507 when the target filesystem would drop below
  the free-space reserve (`ETHOS_UPLOAD_MIN_FREE_MB`, default 512 MiB), so one
  account can no longer fill the disk NAS-wide. Applies to single and chunked
  uploads, including the cross-filesystem finalize step.

## [2.56.0] - 2026-12-10

### Added
- Terminal: paste images from the clipboard (desktop app and `/terminal` PWA) —
  the image is saved as `pasted-<timestamp>.png` (in the session's current
  directory, inside the container for container targets, else `/tmp`) and its
  path is inserted into the prompt; nothing runs until you press Enter.

### Fixed
- Terminal: large clipboard pastes (whole files, long logs) no longer stall or
  kill the session — PTY input is now pumped in chunks with backpressure
  instead of one blocking write that overflowed the tty's ~4 KiB buffer.

## [2.55.0] - 2026-12-10

### Added
- Photos: albums can now be shared as public links (issue #5) — the Shared
  Links app gains a “Photos album” picker and serves the album as a gallery
  page, thumbnails, per-photo downloads and a .zip to anyone with the URL,
  no account needed. The share is live (album edits follow), private and
  encrypted items are always excluded, and it dies with the album.

## [2.54.0] - 2026-12-10

### Added
- Terminal (phone/desktop PWA): new installable app at `/terminal` — host,
  sudo, user, container and AI agent sessions with the same tmux persistence
  as the desktop window, plus a notification when a long command finishes or
  the session ends (e.g. an agent task completes). Admin accounts only;
  Settings → Updates links it like the other phone apps.

## [2.53.2] - 2026-12-10

### Changed
- Music (phone PWA): `music.js` split into focused modules (views, player UI,
  actions, routing) with the same behaviour — faster to change, no user-visible
  difference; the service worker precaches the new module graph.

## [2.53.1] - 2026-12-09

### Fixed
- Terminal: the target picker now lists **running containers** — it called a
  non-existent endpoint (`/api/docker/containers`), so it always claimed Docker was
  unavailable (9efe1db-era regression surface, fixed at `fix(terminal)`).
- Terminal: installed **AI agent CLIs** (pi / opencode / claude) now appear in the
  target picker — the backend supported them but the UI never offered them.
- Terminal: stale tmux sessions are reaped by **last activity**, not creation time,
  so a session used yesterday is no longer killed when it detaches today.
- Terminal: reloading the page **re-attaches to the same persistent session** — the
  session id is now kept in `sessionStorage`, so a reload no longer orphans the old
  tmux session and starts a fresh one.

### Changed
- Terminal: when the shell exits, the tab **stops** instead of silently respawning a
  new shell — status reads "shell exited — pick a target to reconnect".
- Terminal: PTY output is **backpressured** (reads pause above an 8 MiB buffer), so a
  stalled browser tab can no longer grow server memory without bound.
- Terminal: the WebSocket accepts the **session cookie** as an auth fallback, so the
  JWT no longer has to travel in the URL / access logs.

## [2.53.0] - 2026-12-09

### Changed
- Terminal: **every target is now admin-only** — `container:<name>` and `user:<name>`
  previously let any logged-in user open a shell (docker exec bypasses path_scope and
  file permissions). Non-admins get close 4003; `/api/terminal/options` answers 403;
  the app is hidden from non-admin desktops.
- Terminal: **sessions survive disconnects and server restarts** — with tmux installed,
  each tab runs in a persistent `et-<sid>` session (`new-session -A`), so reconnecting
  re-attaches to the same shell with its processes and scrollback. Stale unattached
  sessions are reaped after 24 h; without tmux the old ephemeral behavior remains.
- Terminal: session environment is now built from an allowlist (PATH/locale) plus the
  target account's HOME/USER — server secrets no longer leak into shells.
- Terminal: PTY output uses `loop.add_reader` instead of one blocked executor thread
  per session; added a per-user session cap (8, global stays 32) and a 4 h idle timeout
  (close 4000; tmux keeps the work).

### Fixed
- Terminal: invalid `cwd` now closes with 4004 instead of colliding with the auth code
  4003, so the tab shows "invalid working directory" instead of "authentication failed —
  reload the page".
- Terminal: container targets fall back to `sh` when the image has no bash (alpine/busybox).
- Terminal: xterm.js is vendored locally and precached by the service worker — the app
  works offline instead of failing on a CDN error.

### Added
- Terminal: Alt+N (new tab) / Alt+W (close tab) shortcuts; the target picker now uses
  the shared modal (Escape, focus trap, inline validation).

## [2.52.7] - 2026-12-09

### Fixed
- Terminal: the heartbeat keepalive frame (`{"type":"ping"}`) is now dropped instead of typed into the PTY, so `pi` no longer prints stray "ping" into the shell/agent TUI.

## [2.52.6] - 2026-12-09

### Fixed
- Logging: every service now defines its module logger, and the OS image/update
  services log under names that match their file paths, so App Events filtered
  by module is reliable again.

## [2.52.5] - 2026-12-09

### Fixed
- Music: the resolved stream-URL cache is now hard-capped (expired entries first,
  then the oldest fresh ones past 256), so a long listening session cannot grow
  it without bound.

### Changed
- CI: GitHub Actions now runs the fast suite through `scripts/ci_fast.sh`, shared
  with the new Forgejo pipeline; nothing is mirrored to GitHub unless the gate is
  green.

## [2.52.4] - 2026-12-07

### Fixed

- **`ethos-docker` jest minimalny, a nie jeden reguła na sieć.** Pierwsza wersja dodawała
  `allow from <podsieć>` dla **każdego** mostka Dockera — na tej instalacji 17 reguł, z czego 15
  przykrywała już ręczna reguła `172.16.0.0/12`. Teraz podsieć przykryta istniejącą regułą
  **bez portu** nie dostaje własnej reguły, a zbędna reguła `ethos-docker` jest usuwana.
- **Reguła otwierająca jeden port nie liczy się jako „podsieć dozwolona”.** Ręczne
  `allow from 192.168.16.0/20 to any port 22` (obejście dla SSH) nie może wygasić reguły dla całej
  podsieci — inaczej tunel VPN miałby SSH, a Samba (445) zostałaby odcięta. Sprawdzenie patrzy teraz
  na `-p`/`--dport` w regule (`any_port`).

### Changed

- `docs/firewall-access-control.md`: opis zachowania „minimalnego” i wynik na produkcji: **2 reguły**
  (`192.168.16.0/20` VPN, `192.168.0.0/20` Grafana) zamiast 17.
- `tests/test_firewall_access_control.py` 65 → **72** przypadki (`any_port`, pokrycie, powrót reguł po
  usunięciu szerszej reguły, brak fałszywego pokrycia przez regułę portową).

## [2.52.3] - 2026-12-07

### Fixed

- **SSH do NAS-a przez WireGuard działa z włączonym firewallem.** Pakiet VPN trzyma WireGuard
  w kontenerze, więc ruch peera jest SNAT-owany do podsieci Dockera (`192.168.16.0/20` w tej
  instalacji) — `sshd` widzi `SRC=192.168.16.x`, nigdy `10.8.0.2`, a UFW z default-deny input
  odrzucał to, choć tunel był zdrowy (51820/udp to opublikowany port Dockera, DNAT przed UFW).
  Firewall sam dodaje teraz `allow from <podsieć Dockera>` z komentarzem `ethos-docker` dla każdego
  mostka `bridge` (IPv4), usuwa reguły po sieciach, których już nie ma, i robi to przy `ufw enable`
  oraz w tle co 5 min (tylko gdy UFW aktywne) — pakiet doinstalowany po włączeniu firewalla też
  zadziała. W UI `ethos-docker` jest regułą baseline: usunięcie wymaga potwierdzenia i wraca przy
  następnym przebiegu.

### Added

- `maybe_ensure_docker_rules()` — reconcile podpięty pod istniejący sweeper autobana (throttle 300 s,
  bezczynny przy wyłączonym UFW). Docker przydziela `192.168.x/20`, gdy `172.17–172.31` się skończy,
  a taki kontener był dotąd traktowany jak zewnętrzny.
- `_user_rules_entries()` + dekodowanie hex-komentarzy z `/etc/ufw/user.rules`: dotychczas baseline
  rozpoznawał tylko `--comment "…"`, a ten UFW zapisuje `comment=<hex>`, więc własne reguły mogły być
  niewidoczne przy nieaktywnym firewallu.
- `docs/firewall-access-control.md` § „Docker subnets (`ethos-docker`)”, `docs/vpn.md` (SNAT/hairpin
  i dlaczego peer nigdy nie widać jako `10.8.0.x`), `TODO.md` P2-13 (zwężenie zaufania do portów
  administracyjnych).

### Changed

- `tests/test_firewall_access_control.py` 47 → **65** przypadków (parsowanie podsieci, hex-komentarze,
  add/no-duplicate/stale-removal, throttle) i poprawne typy `check()`/`raises()`.

## [2.52.2] - 2026-12-07

### Fixed

- **Jeden nieczytelny pakiet nie zabiera już całego backupu pakietów.** Backup `type: "packages"`
  kopiuje wszystkie wybrane pakiety w jednym przebiegu: błąd `rsync` na jednym z nich (np. `0700`
  `.storage` utworzony przez kontener działający jako root — Home Assistant) przerywał całość,
  wyrzucał snapshoty pakietów już skopiowanych i trzymał ich usługi zatrzymane do końca przebiegu.
  Teraz taki pakiet jest pomijany (`failed`, payload usunięty), a to, co zatrzymał, jest
  **natychmiast** uruchamiane ponownie; pozostałe pakiety trafiają do generacji, a przebieg kończy
  się sukcesem z ostrzeżeniami — tak jak przy `docker-compose` od 2.52.1.
- Komunikaty `app copy failed` / `data copy failed` używają tego samego czytelnego podsumowania
  (ścieżki nieczytelne przez użytkownika `ethos-nas`), a nie urwanego ogona statystyk.

### Added

- `ethos-pack lint` ostrzega, gdy manifest deklaruje folder danych (`data`) i nie ustawia `user:`,
  `PUID`/`PGID` ani `data.uid`/`gid` — kontener działający jako root tworzy foldery `0700`, których
  nie odczyta usługa backupu. Dziś dotyczy `homeassistant`, `jellyfin` i `plex`.
- `docs/packages.md` §data folder: reguła „backup musi móc odczytać folder danych” + obejście
  `setfacl -m u:ethos-nas:rX <folder>` (blokuje maska ACL, nie brak wpisu).

### Changed

- `tests/test_backup_packages.py` 39 → 49 przypadków: przebieg z jednym nieczytelnym pakietem
  (sukces + ostrzeżenia, payload usunięty, usługa podyktowana ponownie, historia).

## [2.52.1] - 2026-12-07

### Fixed

- **Backup: komunikat błędu mówi wreszcie, co jest nie tak.** Awaria `rsync` była raportowana
  z **końca** wyjścia (`text[-300:]`), czyli z bloku statystyk — w powiadomieniu i w Historii
  lądowało urwane w pół słowa `econds … sent 12,439,110,290 bytes`. Teraz komunikat zaczyna się
  od pierwszych linii błędu, np. `rsync exit 23: 2 path(s) unreadable by the ethos-nas service
  user: /…/homeassistant/database, /…/config/.storage — grant it read access
  (docs/service-user.md) or add them to the schedule's exclude list`, a pełne linie błędu trafiają
  do logu zdarzeń. Dotyczy backapu, przywracania, weryfikacji i dry-runu.
- **Jeden nieczytelny projekt nie zabiera już całego backupu docker-compose.** Do tej pory pierwszy
  projekt z folderem bez prawa odczytu (np. `homeassistant/database` owned by `dnsmasq`, maska ACL
  `---`) przerywał cały przebieg: żadnej generacji, żadnego punktu przywracania — co noc. Teraz
  taki projekt jest pomijany (`docker.failed`), jego niekompletny payload usuwany, a reszta
  projektów trafia do snapshotu. Przebieg kończy się jako **sukces z ostrzeżeniami**:
  `warnings[]` w manifeście, w Historii (kolumna „Details”) i w `last_error`, a powiadomienie jest
  ostrzeżeniem, nie zielonym „completed” — tygodniowy raport liczy takie przebiegi osobno. Przebieg,
  w którym padły **wszystkie** projekty, nadal jest błędem.
- **Sprzątanie porzuconego workspace'u backupu.** Katalog `.tmp-<op>` z nieczytelnym podkatalogiem
  nie dawał się usunąć (`shutil.rmtree` → `Permission denied`) i zostawał na dysku docelowym;
  teraz uprawnienia są poprawiane i sprzątanie ponawiane.

### Changed

- `tests/test_backup_logic.py` +10 przypadków (podsumowanie błędu: ścieżki, licznik, kod wyjścia,
  brak „ogonka” statystyk, `file has vanished`), `tests/test_backup_engine.py` +14 (nieczytelny
  folder nazwany w błędzie, brak `.tmp-*` po porażce, izolacja projektów docker).

## [2.52.0] - 2026-12-06

### Added

- **VPN WireGuard na NAS-ie, jako pakiet.** Nowy pakiet `ethos-vpn` w Package Center stawia
  endpoint WireGuard: dodajesz peera (telefon, laptop), pobierasz jego plik `.conf` i importujesz
  w aplikacji WireGuard. Każdy peer działa w trybie pełnego tunelu (cały ruch IPv4 wychodzi w domu)
  albo split (tylko domowa sieć LAN i NAS), a klucze X25519 i preshared generuje NAS — nic nie
  wychodzi na zewnątrz. Okno pakietu pokazuje handshake i licznik transferu, a zmiana peera trafia
  do tunelu w ~4 s, bez restartu kontenera. Szczegóły i kroki sieciowe: `docs/vpn.md`.
- **Nowa capability pakietów `net_admin`.** Manifest może poprosić o `cap_add: ["NET_ADMIN"]`
  i trzy namespaced `sysctls` forwardingu — wyłącznie wewnątrz własnego network namespace
  kontenera. `network_mode: host`, `privileged` i urządzenia hosta pozostają zablokowane dla
  każdego pakietu, a inne capability (`SYS_ADMIN`, `NET_RAW`, `ALL`) są odrzucane. Kontener VPN
  nie widzi więc hostowych interfejsów, tras, UFW ani Caddy.

## [2.51.8] - 2026-12-02

### Added

- **Zmniejszanie całej biblioteki muzyki na NAS.** `POST /api/music/library/optimize` bierze
  każdy plik powyżej progu (domyślnie 8 MB) i przekonwertowuje go do AAC 96/64 kbps w miejscu —
  oryginał jest zastępowany **tylko** po udanej konwersji i gdy wynik jest mniejszy, a sidecar
  `*.meta.json` zostaje z dopisanym `optimized_bitrate`. Postęp: `GET …/optimize`
  (`total/done/failed/saved`), jedno zadanie na raz (409), pliki spoza biblioteki i poniżej
  progu są pomijane. UI: karta w Ustawieniach pakietu `ethos-music` 1.19.0 i przycisk
  „Zmniejsz pliki” w zakładce NAS w `/music`.
- `tests/test_music_optimize.py` (10/10): próg, konwersja w miejscu, sidecar, `saved`,
  nietknięty mały plik, 422 dla nieobsługiwanego bitrate.

## [2.51.7] - 2026-12-02

### Fixed

- **Pływający panel „Zadania” nie pojawia się już w PWA.** Strona telefonu ustawia
  `window.__ethosProgressNoPanel`, więc `core/progress.js` nie montuje desktopowego panelu;
  postęp pobrań jest tam, gdzie ma być — w wierszach „Pobrane” i w pasku nad dolną nawigacją
  (nowy `#mu-dl-task` / `#mu-nas-task`, znikający po zakończeniu).
- **Swipe na wierszach w PWA.** Do tej pory telefon znał tylko gesty pionowe mini-playera;
  teraz wiersz można przesunąć **w prawo = polubienie**, **w lewo = pasek akcji** (Polub /
  Do kolejki / Usuń z playlisty / Pobierz na telefon / Przesłuchane). Krawędzie ekranu
  (24 px) są wyłączone, żeby nie kolidować z gestem „wstecz”, a przeciągnięcie nigdy nie
  staje się kliknięciem.
- `services/bencode.py`: `bdecode()` sprawdza, że górny poziom to słownik (zamiast zwracać
  dowolną wartość pod adresem typu `dict`).

### Changed

- `tests/test_music_pwa.py` 100 → **105** przypadków: brak panelu zadań + zadanie inline,
  swipe w prawo (polubienie), swipe w lewo (pasek), akcja z paska (kolejka), pionowy drag
  nie otwiera paska.

### Package

- `ethos-music-engine` **1.1.0**: pobrania wyłącznie audio (nigdy wideo), m4a **128 kbps**
  zamiast 192, a pliki > 60 MB są przepakowywane do 96 kbps — muzyka z YouTube przestaje
  ważyć 100 MB.

## [2.51.6] - 2026-12-02

### Fixed

- **Czyszczenie historii razem z danymi witryn nie pobiera już wszystkiego od nowa.** Taki
  reset usuwa też localStorage, więc znacznik „urządzenie miało N plików” z 2.51.3 ginął i
  mirror startował od zera. Teraz liczy się **jednorazowa zgoda urządzenia**
  (`ethos.music.offline.mirrorAck`): bez plików i bez zgody `syncPlaylists()` nic nie pobiera,
  a widok „Pobrane” pyta raz — **Odtwórz z NAS** / **Pobierz z YouTube** / **Nie pobieraj na
  to urządzenie**. Instalacja, która ma pliki, dostaje zgodę automatycznie.
- **NAS pamięta, ile utworów miało urządzenie.** Nowy `POST /api/music/device-state {count}`
  zapisuje `device_count`/`device_at` w configu użytkownika, a `GET /api/music/config` je
  zwraca — karta po wyczyszczeniu mówi „na tym koncie było ostatnio N utworów”.
- `routers/auth_pam.py`: `pwd` jest `None` na systemie bez PAM-owego `pwd`, zamiast NameError
  przy enumeracji kont.

### Changed

- `tests/test_music_pwa.py` 96 → **100** przypadków: czysty kontekst (jak po czyszczeniu)
  pyta i nie pobiera, „Odtwórz z NAS” odbudowuje pliki, API licznika urządzenia.

## [2.51.5] - 2026-12-02

### Fixed

- **„Sprawdź pobrane” zawsze korzysta ze świeżego indeksu NAS.** Wcześniej indeks był
  odświeżany tylko przy otwarciu widoku „Pobrane” (cache 60 s), więc weryfikacja z Diagnostyki
  mogła ominąć nowe pliki na serwerze i sięgnąć po YouTube. Teraz akcja wymusza odświeżenie,
  a toast mówi wprost „…odtwarzam (najpierw z NAS)”.

### Docs

- `docs/music-downloads-progress.md`: potwierdzone zachowanie przy odinstalowaniu pakietu
  `ethos-music` — pakiet jest `files`-only, więc config i biblioteka (`download_dir`) zostają
  nietknięte; jedyny ryzykowny wariant (katalog w `<DATA_DIR>/packages/data`) jest zablokowany
  od 2.51.4.

## [2.51.4] - 2026-12-02

### Fixed

- **Katalog muzyki nie może leżeć w danych aplikacji.** Odinstalowanie pakietu z usunięciem
  danych czyści `<DATA_DIR>/packages/data/<id>`; gdy `download_dir` wskazywał w to miejsce,
  aktualizacja zabierała całą bibliotekę. `POST /api/music/config` odrzuca teraz taką ścieżkę
  (422, także dla admina), a `music_dir()` przy starym configu w `<DATA_DIR>` loguje ostrzeżenie
  i wraca do `~/Music/Ethos`. Nowy test `tests/test_music_library_path.py` (6/6).
- **Typy w `routers/docker.py`.** Kontener bez nazwy nie wywala już komunikatu (`_container_label`
  zamiast `container.id[:12]` na `None`), filtr compose ma poprawny typ, a odpowiedź
  `_engine_prune_all` jest parsowana w `try/except` z czytelnym 502. `routers/editor.py`:
  `pattern`/`needle` zainicjowane przed rozgałęzieniem (pyright nie łączył ich z `regex`).

## [2.51.3] - 2026-12-02

### Fixed

- **Pobrane pliki nie giną bez śladu i nie są ściągane drugi raz.** Po wyczyszczeniu danych
  witryny (albo reinstalacji) telefon najpierw szuka brakującego utworu w bibliotece NAS
  (`GET /api/music/library` → `/api/music/library-file`) i kopiuje go po LAN, zamiast wołać
  yt-dlp; wiersz dostaje plakietkę „z NAS”. Jeśli NAS nie ma pliku, zostaje dotychczasowy
  strumień — nic się nie psuje.
- **Koniec cichego masowego re-downloadu.** Licznik `ethos.music.offline.count` pamięta, ile
  plików urządzenie miało. Gdy po czyszczeniu jest ich zero, mirror **nie startuje sam**:
  widok „Pobrane” pokazuje kartę „Pobrane pliki zniknęły” z akcjami **Odtwórz z NAS** /
  **Pobierz od nowa**.
- **Trwałe przechowywanie jest widoczne.** Diagnostyka i „Pobrane” pokazują, czy magazyn jest
  trwały, z przyciskiem „Ustaw trwałe przechowywanie” (plus jednorazowy pasek powyżej 50 MB).
- **Ręczne usunięcia są trwałe.** Anulowane i usunięte pobrania trafiają do
  `ethos.music.removed`, więc mirror ani „Sprawdź pobrane” ich nie wskrzeszają po czyszczeniu
  historii.

### Changed

- `tests/test_music_pwa.py` 90 → **96** przypadków: adopcja z NAS, fallback na stream,
  nagrobek po anulowaniu, rozpoznanie utraty plików i odbudowa z NAS.

## [2.51.2] - 2026-12-02

### Changed

- **`/music` otwiera duże playlisty ~13× szybciej.** Lista utworów (playlista, „Polubione”,
  kolejka odtwarzania, biblioteka NAS) buduje się teraz w kawałkach po 120 wierszy, a resztę
  doczytuje scroll — kolejka liczy wiersze po indeksach modelu, więc „w górę / w dół / usuń”
  działa też poza pierwszym ekranem. Playlista z 2 000 utworów blokowała dotąd dotknięcie na
  ~800 ms i tworzyła 14 000 węzłów; teraz to ~60 ms i 1 000 węzłów. Wiersze poza ekranem nie są
  stylowane (`content-visibility`), więc przewijanie długiej listy jest tańsze.

### Fixed

- **Testy: trzy nieaktualne suite'y muzyczne.** `test_music.py`, `test_music_smoke.py` i
  `test_music_add_to_playlist.py` sterowały interfejsem desktopowym, który przeniósł się do
  pakietu `ethos-music` (commit `4957692`), więc od tamtej pory były czerwone. Leżą teraz w
  `tests/reference/` jako dokumentacja, a okno pakietu pilnuje `tests/qa_package_music.py`
  (17 przypadków, mierzy też wydajność). `test_music_pwa.py` 90/90, QA-N zielone.

## [2.51.1] - 2026-12-01

### Fixed

- **Rozdziały podcastów faktycznie w kodzie.** 2.51.0 opisało funkcję w dokumentacji, ale commit
  z kodem nie powstał (drzewo zostało zresetowane przez updater między testem a commitem), więc
  `/api/music/chapters` zwracał 404. Teraz w drzewie są: `chapters_url` w parserze feedu, endpoint
  `GET /api/music/chapters?url=` (SSRF-guard, tylko JSON, cap 1 MiB, normalizacja `{start, title}`)
  oraz arkusz „Rozdziały” w aplikacji. Testy: `test_music_episode_proxy` 29/29, `test_music_pwa` 90/90.
## [2.51.0] - 2026-12-01

### Added

- **Rozdziały podcastów.** Parser feedu czyta `<podcast:chapters url>` dla każdego odcinka,
  `GET /api/music/chapters?url=` pobiera dokument przez ten sam SSRF-guard co audio odcinka
  (tylko JSON, cap 1 MiB) i normalizuje `{startTime, title}` → `{start, title}`. W arkuszu odcinka
  jest „Rozdziały”: lista z czasami, a tapnięcie zaczyna odcinek od tego miejsca.
- Parser toleruje brak rozdziałów (puste `chapters_url`) — starsze feedy działają bez zmian.
## [2.50.1] - 2026-12-01

### Fixed

- **Szybszy start utworu, który nie jest pobrany.** Odtworzenie strumienia kosztowało
  rozwiązywanie URL-a przez yt-dlp na NAS (2–10 s), bo `player` ustawiał `audio.src` na
  `/api/music/stream` i czekał, aż serwer to zrobi. Teraz aplikacja **rozgrzewa cache**:
  przy zmianie utworu/kolejki wysyła `GET /api/music/resolve?video_id=` dla dwóch następnych
  pozycji kolejki (pomija pobrane, odcinki i radio). Backend trzyma rozwiązane URL-e 30 min,
  więc następny utwór startuje bez tego opóźnienia.
## [2.50.0] - 2026-12-01

### Added

- **Web Share Target**: „Udostępnij → EthOS Music” z YouTube, aplikacji podcastowej czy przeglądarki
  otwiera PWA z linkiem. Arkusz oferuje odtworzenie, pobranie na telefon, dodanie do playlisty
  i pobranie na NAS; nieznany link kończy się ostrzeżeniem, a query jest czyszczone, więc reload nie
  otwiera arkusza ponownie.
- **Ekran Diagnostyka** (`?view=diagnostics`, także w menu ⋯): stan trwałości miejsca, magazyn
  (OPFS/IndexedDB), liczba plików/sierot/bajtów, zużycie quota, ostatnia weryfikacja, czasy bootowania,
  kontrola service workera, ostatnie błędy połączenia i wersja aplikacji — plus „Kopiuj raport”.

### Fixed

- Zniekształcony token nie renderuje już powłoki (QA-004), a przełączanie widoków nie skanuje
  pobrań raz na playlistę (QA-001) — patrz 2.49.4.

## [2.49.4] - 2026-12-01

### Fixed

- **Zniekształcony token nie otwiera już powłoki (QA-004).** `authed()` wymaga teraz claimów,
  których aplikacja używa (`username`/`sub` + `exp`); wcześniej `{}` z uszkodzonego JWT było
  traktowane jak sesja i ekran logowania pojawiał się dopiero po pierwszym 401.
- **Szybsze przełączanie widoków (QA-001).** `updatePlaylistBadges()` buduje jeden indeks pobrań na
  wywołanie zamiast pełnej migawki per playlista (koszt rósł jak playlists × downloads), a
  `hydrateCovers()` pomija okładki już rozwiązane (`data-cover-done`), więc ponowny render karty nie
  sięga do IndexedDB. Zmierzone: przełączenie zakładki nadal ~150 ms na emulacji, ale koszt nie
  skaluje się już z liczbą playlist.

### Verified

- QA macierz `tests/qa_music_deep.py`: **51/51**, regresja `tests/test_music_pwa.py`: **90/90**.
## [2.49.3] - 2026-12-01

### Fixed

- **Miniatury plików nie wywalają się, gdy rejestr zadań jest zamknięty.** `task_registry.spawn()`
  może zwrócić `None`; kod wołał wtedy `None.add_done_callback()` i `await None`. Teraz w takiej
  sytuacji zwracamy oryginalny plik (ta sama ścieżka co przy błędzie renderowania).
- `extract_archive_api` deklaruje `dict | JSONResponse` (trasa ma `response_model=None`, bo FastAPI
  nie umie zbudować modelu z unii odpowiedzi) — bez tego analiza typów zgłaszała błąd, a FastAPI
  próbował zbudować niepoprawny response model.
- `metadata/service.py`: `mask_config` rzutuje provider na `str` przed użyciem jako klucz etykiety,
  a `_extract_matches` ma jawnie `dict` (None nie trafia już do `.items()`).
## [2.49.2] - 2026-12-01

### Fixed

- **Szybszy start `/music`.** Pierwszy ekran renderuje się z migawki IndexedDB, zanim przyjdą trzy
  zapytania do NAS (`state`, `radio/state`, `sharing/incoming`), a `navigator.storage.persist()`
  nie blokuje już pierwszego malowania (prosi o trwałość w tle i tylko raportuje wynik). Wcześniej
  ekran stał pusty do końca `initOffline` + `loadState`.
- **Dolne menu i wiersze reagują natychmiast na dotyk.** Dodane `touch-action: manipulation`
  i wyłączony tap-highlight (bez tego Android dokłada ~300 ms opóźnienia od double-tap zoom), a pasek
  nawigacji ma własny `z-index` nad mini playerem i przyklejonymi elementami.

### Changed

- `.pi-lens.json`: reguły stylu `prefer-for-of` / `no-nested-ternary` są wyłączone **tylko** dla
  `frontend/static/**` (vanilla ES modules z szablonami); zostają aktywne dla backendu, skryptów i testów.

## [2.49.1] - 2026-12-01

### Added

- **Biblioteka NAS grupowana po wykonawcy** z nagłówkiem `▶ Wszystko (n)` odtwarzającym całą grupę
  (biblioteka NAS nie ma tagu albumu, więc wykonawca to jedyne sensowne grupowanie).
- **Licznik odtworzeń i sekcja „Najczęściej grane”** w Bibliotece (`ethos.music.plays`, cap 1000
  kluczy); sekcja pojawia się dopiero, gdy coś zostało zagrane.
- **„Odcinki: ostatnie N”** per podcast (`ethos.music.keepPlayed`, 0 = wszystkie): po skończonym
  odcinku pobrania subskrypcji są przycinane do N najnowszych — nigdy nie usuwa przypiętych,
  utworów ani sierot; silnik emituje w tym celu zdarzenie `episode-finished`.

## [2.49.0] - 2026-12-01

### Added

- **Zmiana nazwy playlisty** (`PATCH /api/music/playlists/{pid}`): przycisk w nagłówku playlisty,
  walidacja 1–200 znaków, „Polubione” zachowuje stałą nazwę (409).
- **Szukanie w playliście**: pole filtruje wiersze w miejscu, bez przebudowy widoku.
- **Import listy M3U** (`POST /api/music/playlists/{pid}/import-m3u`): wklejasz listę, serwer
  dopasowuje wpisy do biblioteki NAS po nazwie pliku, potem po tytule, i zwraca raport
  `added` / `matched` / `unmatched` — nic nie ginie po cichu; powtórny import nic nie duplikuje.

### Not in this release

- Multi-select (tryb zaznaczania), sekcje „Ostatnio dodane” / „Najczęściej grane” z licznikiem
  odtworzeń i grupowanie biblioteki NAS po wykonawcy zostały odłożone do 2.49.1 — wymagają
  osobnego zestawu testów UI i nie blokowały wydania rename/search/M3U.

## [2.48.0] - 2026-12-01

### Added

- **Korektor (EQ) + normalizacja głośności.** Pięć pasm (60/250/1k/4k/12k Hz, ±12 dB)
  i kompresor normalizujący w grafie WebAudio, presety Płasko / Bas / Wokal / Góra, domyślnie
  wyłączone. Graf powstaje tylko po włączeniu EQ lub normalizacji, więc zawieszony `AudioContext`
  nie może wyciszyć zwykłego odtwarzania.
- **Prędkość per podcast** (0,5–3×): chip w nagłówku podcastu ustawia tempo tylko dla niego
  (`ethos.music.rateByPodcast`), globalne ustawienie zostaje dla reszty.
- **Wyłącznik „po N utworach”** (1–10) z 10-sekundowym fade-out przez gain node; dotychczasowe
  tryby (minuty, „koniec utworu”) bez zmian.
- **A–B loop** w odtwarzaczu (dwa chipy, „A–B ✕” czyści) oraz **„Pomiń intro”** per podcast
  (sekundy, maks. 300) — odcinek startuje za intro.

### Known gaps

- Crossfade z nakładaniem dwóch ścieżek **nie został wydany**: graf gain jest gotowy (fade-out działa),
  ale przejście z nakładaniem wymaga drugiego elementu `<audio>` w silniku i osobnego testu
  odtwarzania — trafia do 2.48.1, żeby nie ryzykować stabilności odtwarzania.

## [2.47.0] - 2026-12-01

### Added

- **Eksport do telefonu.** W menu utworu jest „Eksportuj do telefonu” (zapisuje prawdziwy plik do
  `Downloads`), a w nagłówku playlisty „Eksportuj ZIP” — archiwum z plikami audio, `playlist.m3u8`
  (kolejność importuje każdy odtwarzacz) i `README.txt` z listą pominiętych utworów. Nowy endpoint
  `GET /api/music/export/zip` (JWT lub `?token=`): limit 300 plików / 2 GiB (`413`), pusta playlista
  `409`, nieznana `404`, jeden eksport naraz (`429`). Archiwum powstaje w pliku tymczasowym i jest
  usuwane po wysłaniu, więc 2 GiB nie trafia do pamięci procesu.
- **„Tylko Wi-Fi”**: kolejka pauzuje, gdy znany typ połączenia nie jest Wi-Fi/Ethernet (nieznany typ
  nigdy nie blokuje), i wznawia się po powrocie na Wi-Fi.
- **Budżet per playlista**: „Ile utworów z playlisty pobierać” (0 = wszystkie) ogranicza mirror, a karta
  i nagłówek playlisty pokazują jej rozmiar (`12 utw. · 84 MB`).

### Fixed

- Panel zadań (`core/progress.css`, z-index 9989) leżał nad arkuszem i odtwarzaczem, zasłaniając dolne
  przyciski arkusza (np. „Dodaj do playlisty” przy trwającym pobieraniu). Modal jest teraz wyżej
  (arkusz 9995, odtwarzacz 9990), a toasty dalej na wierzchu.
- Gdy kolejka jest wstrzymana, nowo dodane pobrania pokazują się jako „wstrzymane”, a nie „w kolejce”.

## [2.46.0] - 2026-12-01

### Added

- **Pobrania muzyki na telefon są trwałe.** Audio leży teraz w Origin Private File System
  (prawdziwe pliki przeglądarki), a nie w IndexedDB: odtwarzanie czyta `File` strumieniowo, zamiast
  kopiować cały utwór przez pamięć. Migracja istniejących pobrań jest jednorazowa i bezpieczna —
  blob kasowany dopiero po sprawdzeniu rozmiaru kopii, przerwanie wznawia się przy następnym starcie.
- **Aplikacja nic nie usuwa sama.** Utwór, który wypadł ze wszystkich playlist, zostaje na telefonie
  oznaczony jako sierota. Nowy ekran **Konserwacja** (`?view=maintenance`, także z menu) pokazuje
  sieroty z rozmiarami i zwalnia miejsce tylko na żądanie: 🔒 zostawia na stałe, 🗑 usuwa,
  „Usuń wszystkie sieroty” po potwierdzeniu.
- **„Sprawdź pobrane”**: weryfikuje każdy plik względem manifestu i automatycznie kolejkuje brakujące
  lub obcięte; to samo robi ograniczony sweep przy starcie.
- **Panel trwałości w Ustawieniach**: czy przeglądarka przyznała trwałe miejsce (`persist()`), gdzie
  leżą pliki (OPFS / IndexedDB), liczba plików i sierot, wynik ostatniego sprawdzenia.

### Changed

- Mirror playlist **nie kasuje** już utworów usuniętych z playlisty — oznacza je jako sieroty
  (zgodnie z zasadą „nic nie ginie bez decyzji użytkownika”).
- `offline.stats()` raportuje magazyn, stan trwałości i liczbę sierot; `audio-store.js` trafił do
  precache'u service workera, więc offline startuje także z OPFS.

## [2.45.0] - 2026-12-01

### Added

- **Muzyka: automatyczne pobieranie nowych odcinków podcastów.** Na stronie podcastu jest
  przełącznik „Pobieraj nowe odcinki”: preferencja jest zapisana na urządzeniu, włączenie kolejuje
  kilka najnowszych odcinków, a każde późniejsze odświeżenie feedu dokolejkowuje tylko to, czego
  jeszcze nie ma na telefonie. Odcinki lądują w zwykłej kolejce offline, więc grają bez NAS.
- **Muzyka: zmiana kolejności utworów w playliście.** W menu wiersza doszły „Przesuń w górę” /
  „Przesuń w dół”; klient wysyła całą nową kolejność do `PATCH /api/music/playlists/{pid}/order`.
  Serwer ignoruje nieznane klucze i dokleja na koniec utwory, których żądanie nie wymieniło, więc
  nieaktualny klient nie zgubi utworów; „Polubione” trzyma starą listę `liked` w tej samej kolejności.

### Changed

- **`music.py` rozbity (TODO P2-04).** Wywołania silnika yt-dlp (szukanie z cache, resolve + cache
  strumieni, pobieranie, wersja) przeniesione do `services/ytdlp_service.py`, a katalog muzyki,
  konfiguracja, listing biblioteki i metadane do `services/music_library.py`. Router aliasuje stare
  nazwy, więc endpointy i testy monkeypatchujące `_open_public_media` działają bez zmian;
  `music.pyy` zmalał o ~300 linii.
- **Settings: pole „Folder for new package data” bez stylów inline** — klasy `.ui-field`, `.ui-grow`,
  `.ui-row-stretch`, `.ui-hint` w `ethos-ui.css`. Guard `tests/test_app_ui.py` („Settings has no inline
  style attributes”) jest znów zielony.

### Fixed

- Typowanie w `services/camera_service.py` i `tests/test_music_liked_playlist.py` (`cast` zamiast
  ternarów tracących zawężenie) — bez zmian zachowania.

## [2.44.0] - 2026-12-01

### Added

- **Muzyka na telefonie wygląda i działa jak pełna aplikacja**: na tablecie nawigacja
  zmienia się w lewą szufladę (z „Pobrane”), treść dostaje trzy–cztery kolumny, a odtwarzacz
  staje się wycentrowanym oknem (na szerokich ekranach — panelem z boku). Telefon zachowuje
  dotychczasowy dolny pasek.
- **Mini player z pełną obsługą**: poprzedni/następny, przewijalny pasek postępu, gest
  przesunięcia w górę otwiera odtwarzacz; w pełnym odtwarzaczu gest w dół lub `Escape` zamyka.
- **Prędkość odtwarzania** 0,75–2× (zapamiętana osobno dla utworów i odcinków), **wyłącznik
  czasowy** z presetami, opcją „koniec utworu” i własną liczbą minut, a dla podcastów
  **−15 s / +30 s** oraz „Oznacz jako przesłuchane” z plakietką.
- **Offline-first**: każde wyszukiwanie sprawdza też utwory na telefonie (sekcja „Na tym
  urządzeniu”), a bez sieci to jedyne źródło wyników; w „Pobrane” doszło szukanie, sortowanie
  i przełącznik **„Tylko z urządzenia”**, który pomija w kolejce utwory spoza telefonu.
- **Biblioteka NAS** (zakładka „Na serwerze”): lista plików z serwera, odtwarzanie bez
  pobierania i „Pobierz na to urządzenie”; **„Pobierz na NAS”** dla całej playlisty z kartą
  postępu (silnik yt-dlp pracuje na NAS) oraz **„Zapisz kolejkę jako playlistę”**.
- **Historia odtwarzania** trafia do NAS (raz na utwór na 30 min) i od razu zasila „Ostatnio
  odtwarzane” na ekranie startowym.

### Changed

- Motyw: jasny / ciemny / **automatyczny (z systemu)**; wspólny klucz `ethos-theme` nadal
  przechowuje tylko jasny/ciemny, więc aplikacja desktopowa nie widzi „auto”.
- Status połączenia rozróżnia **„Offline”** i **„NAS nieosiągalny”** (z banerem, przyciskiem
  ponowienia i skrótem do pobranych), a sondowanie `/api/system/status` nie wywołuje już
  wylogowania przy 401.
- Każdy widok ma stan ładowania (szkielety), pusty stan z akcją i kartę błędu z „Spróbuj
  ponownie” zamiast zawieszonego spinnera; elementy dotykowe mają min. 44 px, doszły
  pierścienie fokusa i respektowanie `prefers-reduced-motion`.

### Fixed

- Wyszukiwanie bez sieci nie kończy się już komunikatem o błędzie — pokazuje pobrane utwory.
- Kolejka nie odtwarza w trybie „tylko z urządzenia” utworów spoza telefonu i zgłasza to
  jednym powiadomieniem z licznikiem.

## [2.43.0] - 2026-11-28

### Added

- **Backup Manager umie teraz kopiować pakiety EthOS.** Nowy typ harmonogramu `packages`: wybierasz
  zainstalowane pakiety (albo „wszystkie") i dostajesz generację z katalogiem aplikacji pakietu
  (compose + wygenerowany override + pliki), **katalogiem danych** (także gdy leży poza `DATA_DIR`,
  np. `/mnt/SharedDrive/ethos-packages/<id>`), wolumenami Dockera, obrazami i rekordem pakietu.
  Wcześniej jedyny typ „docker-compose" filtrował projekty po folderze źródłowym, którego picker
  pakietu nie potrafił wskazać, a katalogi danych pakietów w ogóle nie trafiały do backupu.
- **Pełny restore pakietów w miejscu**: aplikacja, dane, wolumeny i obrazy wracają, a **brakujący
  rekord pakietu jest rejestrowany ponownie** i usługa startuje (`up -d` z odtworzonym override portów
  i GPU) — odbudowany NAS odzyskuje pakiety z jednej generacji. Istniejący rekord nie jest nadpisywany
  (zmienione później hasła przeżywają restore), a dane idą do **aktualnego** `data_dir` pakietu.
- Ustawienia i źródła pakietów lecą w `packages/_core.json` i są scalane tylko w brakującym zakresie
  (nowe źródła, wpisy własności `system_deps`, brakujące klucze ustawień).
- `GET /api/backup/packages` (admin) — lista pakietów dla kreatora: runtime, stan, katalog danych,
  rozmiar, wolumeny, obrazy. `/api/backup/meta` podnosi `api_version` do 3 i dodaje capability
  `packages`, więc starszy pakiet UI powie „zaktualizuj core" zamiast się wysypać.
- **Muzyka na telefonie pokazuje wreszcie postęp pobierania**: wiersz w „Pobrane" ma procent,
  `12,4 MB / 30 MB`, prędkość i ETA, a nad listą wisi pasek `12/48 na urządzeniu · 34 MB z 120 MB ·
  2,1 MB/s · ~38 s` z akcjami **Wstrzymaj / Wznów / Ponów**. Doszły filtry (Kolejka, Błędy,
  Przypięte), `▶ Odtwórz pobrane` i limit miejsca na muzykę w Ustawieniach.
- `GET /api/music/thumb` — okładki YouTube/podcastów idą przez NAS (SSRF-guard, tylko obrazy,
  cap 5 MiB), więc pobrany utwór nie gubi już okładki po zejściu z sieci.

### Changed

- „Pobierz na telefon" w `/music` **mirroruje** playlistę zamiast przypinać każdy utwór: usunięcie
  utworu ze wszystkich playlist znów zwalnia miejsce na urządzeniu (pojedyncze pobranie z menu
  pozostaje przypięte).
- Pasek postępu muzyki liczy **bajty tego batcha**, a nie liczbę utworów pobranych kiedykolwiek;
  zakończony z błędami pokazuje `failed` z przyciskiem Retry zamiast „Gotowe".
- Harmonogram `packages` domyślnie **zatrzymuje pakiet na czas kopiowania** (`quiesce`), żeby baza
  SQLite/katalog danych był spójny; stan „wolno/czytaj na żywo" jest zapisany w manifeście.
- Backup jest odrzucany, gdy dla wybranego pakietu trwa instalacja/update, a pakiet, którego nie da się
  zatrzymać, przerywa run (zamiast po cichu zapisać niespójne dane). Pakiet zatrzymany, ale bez
  kontenerów, zachowuje listę wolumenów z poprzedniej generacji.
- Restore generacji pakietów jest tylko „w miejscu" — `to_folder` odpowiada 400, bo ścieżki pochodzą
  z rekordów pakietów. Wolumen `packages/_core.json` i rekordy zawierają hasła/tokeny ustawień:
  destynacja backupu musi być folderem, który kontrolujesz (kreator i `docs/backup.md` to mówią).

### Fixed

- Pobieranie muzyki: **anulowanie nie kasuje już bajtów** (wznowienie leci `Range: bytes=<done>-`,
  a „Usuń z urządzenia" to jedyna akcja zwalniająca miejsce), pauza przeżywa reload aplikacji,
  a wstrzymanie z powodu braku miejsca nie zostawia wierszy „w kolejce" na zawsze.
- Lista pobrań nie jest już przebudowywana kilka razy na sekundę (skończyły się skoki scrolla,
  nietrafialne „⋮" i ponowne dociąganie okładek); postęp maluje się w miejscu.
- Zmiana tytułu utworu na serwerze nie powoduje drugiego pobrania i osieroconego bloba — klucz
  wiersza opiera się na id/URL-u, a stare wiersze są migrowane przy starcie.

## [2.42.0] - 2026-11-28

### Added

- **Jellyfin and Plex packages with hardware transcoding.** Two new signed packages
  (`jellyfin` 1.0.0, `plex` 1.0.0) stream the NAS film library and hand transcoding to the host GPU
  instead of the CPU. VAAPI/QuickSync comes from `/dev/dri`, NVENC from an NVIDIA card — both are
  materialised by EthOS in the package's generated `docker-compose.override.yml`, never in the signed
  compose file, so the same package installs on a NAS **without** a GPU and simply transcodes in
  software. Measured on this NAS with the core Videos engine: ~1,9× realtime for 4K H.264 with
  QuickSync vs ~0,8× software.
- **GPU capabilities for packages** (`docs/packages.md` → “Hardware transcoding”). A manifest now
  declares `capabilities: ["dri"]` (Intel/AMD render nodes) and/or `["nvidia"]` (NVENC); without the
  matching capability the compose policy keeps rejecting `devices`, and it now also gates
  `runtime:`, `gpus:` and GPU `deploy…devices[]` reservations, which were previously unchecked.
- **Host GPU probe.** `GET /api/system/status` reports a `gpu` object (render nodes, whether the EthOS
  account can open them, `render`/`video` gids, card vendor/driver from sysfs, and whether Docker has
  the `nvidia` runtime). `GET /api/packages/catalog/{id}` adds `gpu_status`, so Package Center warns
  **before** the install instead of leaving a container that cannot see the GPU. Compose files also get
  `ETHOS_RENDER_GID`, `ETHOS_VIDEO_GID`, `ETHOS_GPU_VAAPI` and `ETHOS_GPU_NVIDIA` for interpolation.
- **`ui.embed: false`** for apps that refuse to be framed (`X-Frame-Options`), as Jellyfin and Plex do:
  the package window shows the “Open this UI in a browser tab” card with the reason instead of a
  permanently blank iframe. A blocked frame fires no event, so the browser cannot be asked.
- Packages detail dialog shows the hardware-transcoding state (“VAAPI/QuickSync available”, “requested
  but unavailable — CPU fallback”, or the exact `usermod -aG render,video` fix) and the installed
  record keeps the applied devices. **Repair ports** is now **Repair ports & devices**: it re-probes
  the GPU on demand, and a plain Stop → Start re-detects a driver or a group change too.

### Changed

- The generated compose override now carries the GPU passthrough next to the port remap; a package
  that needs neither gets no override file at all. The recorded `port_remap` also keeps the full
  mapping (health port included) so a rewritten override can never re-publish a busy port.
- NVIDIA driver/toolkit installation stays manual: the catalog prints the exact commands rather than
  running `apt` behind the operator's back.

## [2.41.1] - 2026-11-27

### Fixed

- **Transcoding picked a hardware decoder for codecs that do not have one.** MPEG-4 Part 2 (XviD/DivX)
  and friends have no Quick Sync/VAAPI decoder, so the encoder died on the first frame and the HLS
  session silently fell back to software libx264 — measured **0,83× realtime**, i.e. permanent
  stuttering. Such files now decode in software and encode on the GPU: **1,87× realtime** measured on
  the same title.
- **4K HDR no longer pretends to stream.** A 2160p HDR10/Dolby Vision source needs CPU tone mapping and
  measured **0,16× realtime** (0,43× when the tone map runs after downscaling, 0,59× at 720p) — a live
  session could only stall. `POST /api/videos/hls` now answers **409** with an actionable message
  ("download it offline, the NAS renders it in the background") instead of buffering forever.
- **Tone mapping runs after downscaling** in the software filter chain: 2,7× faster at 1080p and 3,7× at
  720p for HDR sources, which makes 4K HDR *offline renders* fit inside the 6 h worker timeout instead
  of timing out.
- `video_hls` failure logs no longer drown in `libva info:` noise — the real ffmpeg error is kept, which
  is what made the software-fallback root cause invisible.

## [2.41.0] - 2026-11-27

### Changed

- **Videos start ~2× faster.** The NAS now emits a 1-second first HLS segment (`-hls_init_time`) with the
  encoder GOP pinned to 1 s, so the player shows the first frame after 3,5 s instead of 7,4 s (measured,
  1080p → 720p, Quick Sync, hardware decode). Steady-state segments stay 4 s.
- **Smaller offline files at the same quality.** Downloads are rendered with a 2 s GOP instead of a fixed
  30-frame one: 4–9 % fewer bytes for the same QP/CRF.
- **Correct bitrate cap for cropped 1080p sources.** A 1040/1042/1072-line "1080p" file was silently given
  the 720p cap (2.8 Mb/s); it now buckets by the nearest standard height (5 Mb/s at ≥1000 lines).
- `/videos` player: hls.js no longer runs in low-latency mode (these are 4 s segments), skips the startup
  bandwidth probe, starts on the only rendition and keeps 20/40 s forward + 30 s back buffers with retries.
- Android app: playback buffer tuned for NAS HLS (1 s to start, 30 s ahead) and a multi-audio file that the
  phone can play directly no longer opens a transcode session until the user actually switches the track.

### Fixed

- `TranscodeLimiter` no longer trips the type checker on its lazily created lock.

## [2.40.0] - 2026-11-27

### Added

- **Offline downloads in the Android app now use the NAS export pipeline** (`/api/videos/exports`)
  instead of pulling the raw file: the phone gets a ready-to-play MP4 (HEVC/AC3 MKV is remuxed or
  cheaply re-encoded), the transfer resumes with `Range`, the NAS copy is reused („Gotowe na NAS")
  and a failed transfer retries itself with backoff (5 s → 15 s → 45 s → 2 min); returning to Wi-Fi
  or ending airplane mode resumes immediately. Batch downloading (`Pobierz folder`) and automatic
  resume-on-reconnect are now identical on both clients.
- `GET/POST /api/videos/download-settings` returns a `bps` map (the encoder's own bitrate caps per
  version), and every export job exposes `expected_bytes` — one source of truth for the download
  size estimate shared by the PWA and the Android app.
- `/videos` shows the live transfer speed and ETA next to the progress bar.

### Fixed

- Package windows that talk to a self-signed HTTPS service now explain how to accept the
  certificate instead of failing silently.
- `/videos` no longer leaks per-open `<video>` listeners: reopening a film accumulated handlers
  from previous players (duplicate resume saves, stale error handling).
- `tests/test_video_render.py` waits for the queued render to take over instead of racing a fixed
  100 ms sleep (flaky on a busy NAS).

## [2.39.7] - 2026-11-27

### Fixed

- **Hardened four spots found by a static type pass** (no behaviour change when the happy path is
  taken):
  - Health Monitor no longer annotates the per-device partition map as `object`, so the disk reader
    type-checks cleanly.
  - Cameras: a storage folder that the path scope denies is refused explicitly instead of falling
    through to `Path("")` (the current working directory).
  - Cameras: a hand-edited or truncated `surveillance_exports.json` no longer breaks exports —
    non-object entries in `ops` are dropped instead of raising `AttributeError`.
  - Downloads: the debrid file-selection timeout no longer subtracts from `None` right after an
    automatic file selection (that raised `TypeError` and aborted the poll loop).

## [2.39.6] - 2026-11-27

### Fixed

- **Packages: installing a package that needs a password now asks for it** — a manifest can declare a
  setting that is required with no default (the Web Browser's login password). Clicking *Install* on
  the card fired the install straight away, so it failed with the raw message *Password (at least 8
  characters) is required* and no form ever appeared. The card now opens the package's setup dialog
  with one field per declared setting, checks the required/length rules before starting the job, and
  only then installs. Packages whose settings all have defaults still install in one click
  (`docs/packages.md` → Install-time settings).

## [2.39.5] - 2026-11-27

### Fixed

- **The task panel no longer hides the last button of a window** — the floating progress panel sits
  above every window, so the bottom-right control (for example the `webbrowser` card's *Install* in
  Packages) could end up underneath it. The panel now publishes the space it occupies
  (`--task-panel-h` / `--task-panel-w`, `data-task-panel-state`) and every window — plus the phone
  desktop grid — reserves that strip, so the last row always stays clickable. An idle panel (only
  finished rows) collapses to its header chip and the reserved strip shrinks back automatically;
  clicking the header expands it, and a running task always keeps it open (`docs/progress-ui.md` →
  Footprint).

## [2.39.4] - 2026-11-25

### Changed

- **Books: covers are cached automatically** — every library load stores the missing artwork in the
  background (two at a time, up to 600 per start, paused when offline or with Data Saver) instead of
  waiting for a card to scroll into view or a button press. A cover that answers 404 is remembered
  per version so it is not requested again. Settings keeps the *Okładki na telefonie: N z M*
  counter and the manual **Pobierz brakujące okładki** action for an immediate full pass
  (`docs/books-pwa.md`).

## [2.39.3] - 2026-11-25

### Added

- **Books offline: covers on the phone** — artwork is cached in IndexedDB when a cover is first
  shown and for every downloaded title, so the `/books` library still shows real covers in
  airplane mode. Settings shows how many covers are stored (*Okładki na telefonie: N z M*) and
  a **Pobierz okładki** button caches the whole library before a flight; titles without a cached
  cover keep the typographic jacket (`docs/books-pwa.md`).

## [2.39.2] - 2026-11-24

### Changed

- **Videos: downloads resume by themselves** — no more tapping **Wznów
  wszystkie**. When the connection comes back, the app regains focus or the NAS
  answers again, every failed/paused download is queued anew automatically
  (a row gets two automatic attempts; a transfer that moves bytes resets that
  budget, one that keeps failing waits for you). The button stays as a manual
  escape hatch.

## [2.39.1] - 2026-11-24

### Changed

- **Videos: one tap to download** — the film sheet now has a single
  **Download** button that always takes the fastest path: the NAS copies the
  file when the phone can play it (seconds, no CPU), otherwise it makes a quick
  480p/720p version — never the slow 1080p re-encode. The explicit versions
  moved into a collapsed **Quality** line that shows the real size.
- **Videos: the default download version is now “Auto · fastest”**; an existing
  480p default is migrated once, and a version you pick yourself is kept.

### Fixed

- Saving any Videos setting no longer resets the other options (for example the
  download version or hardware decode) back to their defaults.

## [2.39.0] - 2026-11-24

### Added

- **Books on the phone: full title details** — the `/books` sheet now shows the narrator,
  series and volume, year, publisher, a scrollable description and a link to the metadata
  source. Package `ethos-books` 2.0.0 fills those fields from Apple Books (Poland), Google
  Books and Open Library, parses real-world folder names and audio tags offline, and draws a
  generated poster when no cover exists (`docs/books.md`, `docs/books-pwa.md`).

## [2.38.7] - 2026-11-24

### Fixed

- **Download Station: extraction of premium link downloads**: `debrid_link`
  tasks (RapidGator, Mega, tb7.pl-supported hosts) were created without an owner,
  so auto-extraction read the system/global defaults instead of the account's
  and never ran for a single archive or a multi-part package. They now record
  their owner, and legacy ownerless tasks resolve through the admin's config;
  the same fix makes their `Extracting…` state reach the progress bar.

## [2.38.6] - 2026-11-24

### Changed

- **Videos: smaller and faster downloads**: hardware encoders now run in
  constant-quality mode (QSV ICQ / VAAPI QP) with 5 / 2.8 / 1.5 Mbps caps for
  1080p / 720p / 480p instead of fixed bitrates, sources above 30 fps are capped
  at 30, and HDR10/HLG is tone-mapped to 8-bit H.264 instead of looking washed
  out. The phone's download-size preflight now matches the server caps.
- **Videos: HEVC copies for capable phones**: iPhone/Safari reports HEVC
  support, so the NAS copies the HEVC stream (MKV → MP4 with the `hvc1` tag)
  instead of spending CPU on a re-encode.

### Added

- **Videos: ETA and encoder speed** in the downloads list (for example
  `1.8× · ~4 min`) next to the percentage.
- **Videos: Ready on the NAS**: finished copies stay for 7 days (8 per
  account, 50 GiB cap) and can be saved to another device with one tap — no
  re-encode — or deleted from the NAS in the same sheet.

## [2.38.5] - 2026-11-24

### Added

- **PWAs resume downloads after a NAS restart**: `/videos`, `/music` and
  `/books` treat network errors and 5xx as temporary — the row stays queued and
  retries automatically with a 5 s → 2 min backoff, and immediately when the
  connection returns or the app becomes visible again. Partial video transfers
  keep resuming with `Range`; a permanent 4xx still offers Retry. A Background
  Fetch that died with the restart re-queues instead of asking for a tap.

### Fixed

- **Music and Sticky Notes offline with an expired session**: `/music` opens the
  **Pobrane** view (and the player) instead of the login wall when downloaded
  tracks are on the device, and `/notes` opens the saved notes with the outbox.
  Both reload into the normal sign-in once the network returns.

## [2.38.4] - 2026-11-24

### Added

- **Books: metadata and covers from Open Library** (package 1.5.0): a **Fetch
  metadata** button in the library and an option, on by default, that fills what
  is missing after every scan. Matching understands `Author - Title` file names,
  never overwrites manual edits, retries unmatched titles after 30 days, and
  downloads the cover through the package service (no browser CORS limits).
  Update the package in Package Center to get it.

### Fixed

- **Books on the phone**: a cover replaced by a rescan or by the online lookup
  now shows on the PWA card — cached artwork is keyed by the book's
  `updated_at` instead of being kept forever.

## [2.38.3] - 2026-11-24

### Fixed

- **Docker Manager → Down/Up for a package stack**: the compose command now runs
  with the package environment (`ETHOS_PACKAGE_DATA_DIR` plus the stored
  settings), so a stack whose compose file binds `${ETHOS_PACKAGE_DATA_DIR}` no
  longer aborts with `invalid spec: :/var/lib/grafana: empty section between
  colons`. The same environment helper is now shared by the installer, the health
  probes, cleanup and the Docker Manager.
- **Down/Destroy never leave a stack behind**: when `docker compose` itself
  fails, the project is still removed by its Docker labels (containers, networks
  and — for Destroy — volumes) and the result says why compose failed.

## [2.38.2] - 2026-11-24

### Changed

- **Books: what is already on the phone**: every library card and list row now
  shows its device state — a green **✓ Offline** pill, **↓ n%** while it is being
  fetched, or a quiet **Online** pill — and a **Na telefonie** filter lists the
  titles stored on the device. The detail sheet spells the state out next to the
  size.
- **Books: nicer covers**: titles without artwork render as typographic book
  jackets (deterministic gradient, title, author, initial, spine) instead of an
  emoji placeholder, and the status pills stay visible even when a cover is
  missing.
- **Books package 1.4.0** (Package Center): a scan now picks covers from the
  folder — `cover.jpg`, `folder.jpg`, `front.jpg`, `okladka.*` or an image named
  after the book file/folder — when a title has no embedded art; a PDF folder
  cover replaces the rendered first page. Update the package to get it.

## [2.38.1] - 2026-11-24

### Fixed

- **Download Station extraction defaults**: the one-time switch to
  extract-and-remove can no longer overwrite an account that saves its extraction
  switches at the same moment the migration runs.

## [2.38.0] - 2026-11-24

### Changed

- **Download Station: archives unpack themselves by default**: a finished
  `.zip`, `.tar.*`, `.7z` or `.rar` download is extracted into a folder next to
  it and the source volume(s) are removed after a successful extraction. Both
  switches stay in Download Manager → Settings; accounts whose stored config had
  the old off defaults are switched on once, and a later manual opt-out sticks.
  Multi-part packages wait for every part, start at the first volume and keep
  their sources when a part is skipped, the archive is broken or
  password-protected, or the extractor produced no files. Split `.rar`/`.7z`
  volumes use the `archive-tools` host requirement, now installed as
  `libarchive-tools` + `7zip` (Ubuntu 26.04 no longer ships `p7zip-full`).

## [2.37.0] - 2026-11-24

### Added

- **Phone PWAs: downloads keep running in the background**: `/videos`,
  `/books` and `/music` hand a transfer to the browser (Chrome Background
  Fetch on Android), so it continues after switching to another app — even
  with the PWA closed — with a system progress notification. `sw.js` writes
  the finished file into the right on-device store and the app reconciles its
  download rows on the next start. iOS Safari, Firefox and a refused or
  stalled browser job fall back to the existing in-page resumable transfer.

## [2.36.1] - 2026-11-24

### Changed

- **Folder pickers for package data**: Settings → Packages and a package's
  Installed → Settings now have a **Choose…** button next to the path field — the
  shared file picker opens limited to `/home`, `/mnt` and `/media`, so the folder
  can be picked instead of typed. The path stays editable for power users.

## [2.36.0] - 2026-11-24

### Added

- **Settings → Packages → default data folder**: admins can choose the root folder
  for the data of *new* Docker-based packages (for example a folder on a data
  disk under `/mnt`). Every new package gets `<root>/<package>`; installed
  packages keep the folder recorded at install, so changing the default never
  moves existing data. Leave the field empty to keep the built-in
  package-named folder in the EthOS data store.

## [2.35.1] - 2026-11-24

### Fixed

- **Packages → data folder**: an image that runs as a fixed non-root user
  (Grafana 13 runs as uid 472) could not write to the folder EthOS creates, so
  the container restarted in a loop. A manifest can now declare
  `data.uid`/`data.gid`; EthOS grants exactly that user access with a POSIX ACL
  instead of making the folder world-writable, and re-applies it on install,
  update, a settings save, package start/restart and port repair. Grafana 1.3.0
  uses it.

## [2.35.0] - 2026-11-24

### Added

- **Packages → data folder**: a package can declare where its data lives and
  EthOS mounts a host folder there instead of a hidden Docker volume. The
  install dialog and **Installed → Settings** let you pick any folder under
  `/home`, `/mnt` or `/media` (default: a package-named folder in the EthOS data
  store), so app data can live on a data disk and be handled by Files. Changing
  the folder recreates the service and does not move files; uninstall's “delete
  package data” honours the chosen folder. Host paths and passwords stay out of
  the general package list. Grafana 1.2.0 keeps its database and dashboards
  there.

## [2.34.1] - 2026-11-24

### Fixed

- **Packages → install dialog**: the manifest is nested in the catalog detail
  response, so the new install-time settings fields (and the system-requirement
  hints) were not rendered; the dialog now flattens the manifest first.

## [2.34.0] - 2026-11-24

### Added

- **Packages → install settings**: a package can declare install-time fields
  (an administrator login, a password, a hostname). Package Center shows them in
  the install dialog and under **Installed → Settings**; EthOS keeps the values
  with the package record and passes them to the container as environment
  variables through the signed compose file. Passwords are never returned by the
  API, and saving a value recreates the service so it applies immediately.
  Grafana 1.1.0 uses this for its administrator account instead of the built-in
  `admin/admin`, and InfluxDB-style apps can now offer a real first-run setup.

## [2.33.0] - 2026-11-23

### Changed

- **Files → Trash**: deleting from a data disk no longer copies the file onto
  the system drive. An item on another filesystem now moves into a hidden
  `<mount>/.@Recycle/<user>` bin with a plain rename — instant and no SSD
  space — while the Trash view, restore, retention, usage and the desktop badge
  keep working across every volume. `.@Recycle` is hidden from the file list,
  search and backups; `ETHOS_TRASH_VOLUME_LOCAL=0` restores the old behaviour.

### Fixed

- **Files**: “Move to Trash” on `/mnt` or `/media` could take minutes (and
  double the space) for a multi-GB file, because the item was copied byte by
  byte into `DATA_DIR/trash` on the system SSD. The trash operation also skips
  its size pre-walk when every path renames into a volume bin.

## [2.32.0] - 2026-11-23

### Changed

- **Files**: video thumbnails are always the plain 320 px frame. The grid asks
  the backend for `face=0`, so File Manager no longer runs (or waits on) the
  media-enhance face-detection pass; the plain frame also has its own cache
  slot, so it never competes with Photos' face-aware crop.

### Removed

- **Files**: the "cinematic / compact video preview" toggle and its enlarged
  (up to 507×285, 640 px source) grid mode were removed — video tiles keep the
  standard 16:9 frame. Photos still uses face-aware thumbnails.

## [2.31.4] - 2026-11-23

### Added

- **Settings → Updates, Browser extension**: a card for the EthOS NAS Downloader
  (Chrome, Edge, Brave, Vivaldi) with a Download button. It prefers the zip
  deployed on the NAS (`apks/extension/`), showing its exact version and serving
  it through the tokenized `/api/app/download?app=extension`; without a deployed
  package it falls back to the GitHub release asset. `GET
  /api/app/version?app=extension` advertises the package (version from the
  filename, sha256, size); `ETHOS_EXTENSION_ZIP_PATH` overrides the location.

## [2.31.3] - 2026-11-23

### Added

- **Settings → Updates**: a **Browser extension** card downloads the latest
  EthOS NAS Downloader zip (Chrome, Edge, Brave, Vivaldi) with the load-unpacked
  steps. The stable `ethos-nas-downloader.zip` comes from the extension's GitHub
  releases (override with `ETHOS_EXTENSION_DOWNLOAD_URL`); every account can
  download it.

## [2.31.2] - 2026-11-23

### Added

- **Settings → Updates**: the EthOS NAS card has a **Download** button for the
  published release (falling back to the running version) — the tagged source
  archive from GitHub. Every account sees the download; *Check for updates* and
  *Update now* stay admin-only.

## [2.31.1] - 2026-11-23

### Fixed

- **Download Manager categories**: a category whose save path is left blank now
  downloads into `<download-dir>/<category>` as the settings editor documents,
  and `.torrent` uploads keep the chosen category. The browser extension's
  right-click *Send link to EthOS NAS* now uses the category picked in its popup
  (it is saved as the send default), so VR/TV/Movies selections land in the right
  folder.
- **Video Station on Intel N100/N150**: QSV transcoding uses the low-power VDEnc
  path, scales with `nv12` and no longer sets a pixel format that oneVPL rejects,
  so hardware encoding works on VDEnc-only iGPUs.

## [2.31.0] - 2026-11-22

### Added

- **Disk Cleaner 2.0 backend**: scans run as background jobs with live entry counts, a
  cooperative Cancel and a partial-result flag instead of a 120 s timeout; `/suggestions`
  computes each junk root in one pass and caches the sweep for two minutes; new
  `GET /api/disk-clean/history`, `POST /api/disk-clean/caches/clean` and an optional
  `{areas:[…]}` body on `POST /api/system/retention/sweep`.
- **Recoverable deletes**: `POST /api/disk-clean/delete` accepts `mode:"trash"` (per-user
  recycle bin, restore from Files) and `async` for byte-level progress through
  `/api/files/ops`; the legacy synchronous response is unchanged for 1.0.x clients.
- **Protected-tree policy**: the cleaner now also refuses `<DATA_DIR>`, the EthOS checkout,
  `/var/lib/docker`, `/etc/ethos-nas` and any ancestor of a protected path, and mounts
  `path_scope.scope_request` on every route.

### Changed

- **Shared trash/permanent deletion workers**: the cleaner hands deletes to
  `files_service.start_trash_operation` / `start_hard_delete_operation`, so chunked progress,
  per-path failure reporting and the deletion audit are the File Manager's.

### Tests

- New `tests/test_disk_clean.py` (41 checks: scan jobs, cancel, suggestion cache/summary,
  protected paths, trash + restore, permanent delete, cache purge, history, area sweep).

## [2.30.3] - 2026-11-22

### Added

- **`GET /api/music/state` is now a modelled response** (`MusicLibraryState`): the five
  top-level sections of the per-user library document (`liked`, `playlists`, `history`,
  `podcasts`, `radio`) are documented in `/docs`, track dicts stay free-form and unknown
  extra sections are preserved. Same JSON on the wire.

## [2.30.2] - 2026-11-22

### Changed

- **Download Station RSS scanner moved into `services/download_rss.py`**: the bounded
  http(s) fetch, the persisted 5000-entry seen set, the per-feed interval gate and the
  whole `scan()` (rule matching, `.torrent` → magnet hop, per-user identity scope) left
  `routers/downloads.py`. The router supplies the config loader, the `AddTaskRequest`
  enqueue path and the bencode parser, and keeps the one-minute loop; same
  `/api/downloads/*` behaviour.

### Tests

- New `tests/test_download_rss_service.py` (16 checks: scheme/cap guards, bounded seen
  set, interval gating, forced rescan dedupe, feed-error isolation, feed filter).

## [2.30.1] - 2026-11-22

### Changed

- **Private vault moved out of the Gallery router**: PIN derivation (PBKDF2-SHA256,
  600k iterations), the AES-256-GCM at-rest format, the 30-minute `ps` session registry,
  plaintext temp files and the decrypt-in-memory private thumbnails now live in
  `services/gallery_private.py`. `routers/gallery.py` keeps only the request-bound glue
  (JWT decode, PIN config lookup, index lookup) plus the endpoints — same paths, same
  responses, `gallery.py` 2310 → 2176 lines.

### Tests

- New `tests/test_gallery_private.py` (37 checks: PIN derivation, header/wrong-key
  behaviour, file round-trip, PIN re-key, session TTL and user binding, 0600 temp files,
  in-memory private thumbnails). PIN set → verify → change verified live on an isolated
  instance (200/200/200, old PIN 403).

## [2.30.0] - 2026-11-22

### Changed

- **Media pipeline moved out of the Files router**: the thumbnail cache rule (source
  mtime + size sidecar), video master-frame/slot pipeline, custom covers, the Haar face
  crop, image thumbnails and the H.264 transcode worker now live in
  `services/media_cache.py`, `services/thumbnails.py` and `services/transcode.py`.
  `routers/files.py` keeps the HTTP endpoints (same paths, same responses) and
  `gallery.py` / `share_links.py` import the thumbnail service directly instead of
  reaching into the router. `files.py` 2133 → 1362 lines. No behaviour, cache-path or
  API change.

### Tests

- New `tests/test_media_cache_transcode.py` (27 checks: freshness, orphan sweep,
  transcode job lifecycle); `tests/test_video_thumb_pipeline.py` now targets the
  service.

## [2.29.9] - 2026-11-22

### Changed

- **Download URL/path guards moved into `services/download_urls.py`**: premium-hoster
  detection, the default file name, scheme validation, the private-IP block list (SSRF guard),
  `safe_join` (torrent-metadata and symlink escapes) and `unique_dest` are now pure,
  unit-tested helpers (`tests/test_download_urls.py`). No behaviour or API change.

### Fixed

- **Updates: *Update now* no longer does nothing.** The 2.29.4 helper rewrite
  dropped its state paths, so the helper exited before writing any result and the
  card kept offering the same version; the paths are restored and a guard now
  fails the build when a helper variable is undefined (4d450a2).

## [2.29.7] - 2026-11-22

### Added

- **Downloads: a second link provider now works as a fallback.** The slot in
  Settings → Providers is a preference, not the only option: when tb7.pl cannot unlock a
  RapidGator/hoster link, the engine immediately retries with the AllDebrid account already
  stored (which unlocks any host). A host tb7.pl does not list is routed straight to
  AllDebrid, and resetting a failed link re-tries the whole chain — the task then shows
  which provider actually fetched it.
- **Downloads: a premium hoster page is never saved as HTML.** Pasting a RapidGator (or
  other file-host) link without a provider that can unlock it now answers 400 with the
  configured providers instead of downloading the landing page.

### Fixed

- **Progress panel: × stays dismissed.** A progress tick re-opened the panel every
  250 ms and an empty queue showed a blank panel — both are fixed (b350d62).
- **Videos: offline downloads resume** after a reload, a locked screen or a dropped
  connection instead of restarting a multi-GB file from zero (72c0efb).
- **Music: offline downloads resume** from the last stored byte, with parts assembled only
  after the final part lands (6ef6425).

## [2.29.6] - 2026-11-22

### Changed

- **Queue order and retry timing moved into `services/download_engine.py`**: which waiting
  task starts next (priority, then FIFO) and when the retry timer should fire are now pure,
  unit-tested helpers (`tests/test_download_engine_queue.py`). No behaviour or API change.

## [2.29.5] - 2026-11-22

### Changed

- **The watch-folder scan pass moved into `services/watch_folders.py`**: torrent iteration,
  bounded infohash/filename dedupe and the move into `.processed/` (unique names on collision)
  are now unit-tested (`tests/test_watch_folders.py`); the router still owns the scanner
  thread, the per-user path scope and task persistence. No behaviour or API change.

## [2.29.4] - 2026-11-22

### Changed

- **Download engine policy moved into services**: the daily transfer window (`in_window`,
  `seconds_until_window`, overnight windows included) and the retry decision/backoff
  (`is_retryable`, `retry_delay`) now live in `services/download_schedule.py` and
  `services/download_retry.py`, covered by `tests/test_download_schedule_retry.py`.
  Behaviour is unchanged — this is the next slice of the `downloads.py` split.

## [2.29.3] - 2026-11-22

### Fixed

- **Uninstalling a window-only package can now delete its configuration.** The Cameras
  package (`ethos-surveillance`) is only the UI: cameras, settings, motion events and
  the live window live in the core, so removing the package left them behind and the
  recording engine kept restarting ffmpeg for cameras nobody could edit any more
  (`Camera … live failed: Connection refused` in the log, forever). Uninstall now offers
  "Delete package data and configuration" (pre-ticked when the package has no data root
  of its own), stops the pipelines and deletes the camera state; recordings are kept.
- **Leftover core state appears in Packages → Unused package data**, so a package that
  was already removed can still be cleaned up (`DELETE /api/packages/orphans/{id}` now
  purges the core state as well).

## [2.29.2] - 2026-11-22

### Fixed

- **Invalid request bodies are rejected with a 422 that names the field**, instead of a
  silently ignored key. Covered: Music (download, batch download, config, state import,
  radio state, liked/playlist/history tracks, podcast subscribe), Video Station
  (config, resume, metadata refresh), Gallery folders/options and the download settings
  (partial config stays partial). Every payload the bundled Music, Photos and Video apps
  send keeps working unchanged.

### Changed

- **File search moved out of the router** into `services/search_service.py` (name walk,
  skip list, type/size filters, real-mount discovery, default scopes, result merge), with
  `tests/test_search_service.py`. First slice of the `files.py` split; no API change.

## [2.29.1] - 2026-11-22

### Fixed

- **Settings → Updates no longer hangs at “fetch” with no progress.** On a
  freshly imaged appliance the root helper aborted before writing any result:
  `/etc/ethos-nas/update.conf` named the build account as the repo owner, which
  does not exist once the image is claimed by the admin created at first boot
  (`runuser: user ethosadmin does not exist`). The helper now resolves the
  owner from `INSTALL_DIR`, reports every exit path through an `EXIT` trap, and
  records its PID so the backend can tell a dead helper from a slow one; the
  backend finalizes a dead job as a failure (with the step and a journalctl
  hint) instead of showing a spinner for two hours. Installs that already ship
  a single-tag clone refspec also fetch branches and tags explicitly, and no
  git command can block on a credential prompt.

## [2.29.0] - 2026-11-22

### Added

- **Ctrl+K command palette** covering every app and every Settings section — 18 windows
  and nine settings panes are too many for a desktop grid.
- **Service Manager absorbs System Services**: four tabs (All · Containers · Systemd ·
  EthOS NAS), a **Logs** button on every row that opens the one Logs viewer on that unit or
  container, and the EthOS unit card with its restart/stopping/boot controls. Old
  `openApp('systemd')` links and pinned icons migrate to the merged window.
- **SMART disk details**: the full attribute table with changes since the previous sample,
  a 24 h temperature chart, drive self-tests (short / long / abort) and the drive's own
  self-test log. History is recorded by the health monitor (`smart_history.json` v2) and
  read through `GET /api/smart/history` — the request path never probes a disk.
- **Cron schedules are validated and previewed**: real 5-field/`@macro` parsing, a human
  description and the next run per job, and a live “next three runs” preview while typing
  (`GET /api/cron/preview`). A typo can no longer be saved as a job that never fires.
- **Process Manager details**: full command line, PPID, container and start time, an
  explicit SIGKILL next to SIGTERM, and a jump to a container's logs.
- **Network per-interface rates**: live RX/TX every 5 s, error/drop totals, copy buttons for
  IP and MAC, and a Firewall link for admins.
- **Universal Search** keeps recent queries, sorts by newest/name/size and opens the
  containing folder in Files.
- **Overview health alerts**: failed systemd units, near-full disks, SMART failures and high
  temperatures appear on the dashboard with a jump to the app that fixes them; memory now
  shows swap, and every card drills into its app.

### Changed

- Core apps hand paths and sections to each other through `core/app-links.js` instead of
  parking them on `window.*`; package apps keep their documented `__fm*Ctx` contract.

### Fixed

- SMART no longer replaces a healthy disk list with “Could not read SMART data” (a
  block-scoped variable was read outside its scope).
- Storage and Shared Links stop printing “GB GB” on sizes; both use the shared formatter.

## [2.28.8] - 2026-11-22

### Fixed

- **"Camera storage almost full — 0.0 GiB of 0.0 GiB used" no longer appears
  every five minutes.** The retention janitor compared the recordings against a
  budget that already *includes* them, so on a full volume the check was always
  true — and it ran even with no cameras left, which is why the warning kept
  coming after the cameras were removed. The janitor now stops when no camera is
  configured, needs at least 256 MiB of recordings, re-alerts at most every six
  hours and says what actually happened (“X GiB recorded · volume 98 % full — no
  room left for new recordings”).
- **An unreachable camera no longer spawns ffmpeg every two seconds.** A dead
  live/archive process was replaced before the failure was charged, so the
  5/15/60 s backoff never applied and every tick left a new recording directory
  behind (the real reason that volume filled up).

## [2.28.7] - 2026-11-22

### Added

- **Sharing → Shared by me can start a new share** without leaving the app: “Share
  folder…” and “Share file…” open the same picker and recipient dialog the Files
  context menu uses, so a view-only grant no longer requires finding the item in
  Files, Photos or Music first.
- **Storage has a Refresh button on every tab** (Disks, Partitions, USB), and the
  **SMART Disk Health** window refreshes itself every 60 s with a “checked · updated
  HH:MM” line, so temperatures and power-on hours stay current.
- **Shared Links shows the public URL on each row**; Copy now confirms (“Copied”) and
  the URL is visible for copying by hand when the clipboard API is unavailable.

### Fixed

- Windows that failed to load (Storage tabs, SMART, System Services) now offer a
  working **Retry** instead of a dead error card.
- Overview, Storage and SMART use the shared byte / rate / uptime formatters, and
  Shared Links lost the “GB GB” suffix on device sizes.
- Shared Links has its own desktop icon glyph and gradient instead of the generic
  fallback, and the icon set no longer carries a duplicate key.

### Changed

- The Terminal status dots and error text use theme tokens, so they switch with
  light/dark instead of staying on dark-only hex colours.

## [2.28.6] - 2026-11-22

### Added

- **Package Center shows when a package runs on a re-mapped port** ("port 3000
  was already in use, so this package listens on 3124") and offers a **Repair
  ports** action (`POST /api/packages/<id>/repair-ports`). It matters after a
  boot in which another compose project grabbed the port first: the package
  container could no longer bind and sat dead. Repair re-plans the mapping,
  rewrites the generated compose override and recreates the service, and the
  catalog now reports the effective `ui.port` instead of the manifest's
  original one.

## [2.28.5] - 2026-11-22

### Fixed

- **A package whose port is already taken now installs anyway.** Many hosts run
  another compose project (or a dev server) on the port a package asks for, and a
  signed compose file cannot be edited. EthOS now publishes the package on the next
  free port: it writes a compose override with `ports: !override`, stores the
  effective port in the package record and everything — the window, the package
  proxy, health probes — follows. The remapped port stays the same across updates,
  so a bookmarked URL keeps working. Venv/native packages cannot be remapped and
  still report “Port 3000 is already used by <container>”, because EthOS starts
  those processes itself.

## [2.28.4] - 2026-11-22
 - 2026-11-22

### Fixed

- **`install.sh` can install inside an image build chroot.** The port-9000 guard
  refused to continue when a NAS was already listening on the build host — the
  chroot shares its network namespace, so the check was always a false positive
  (the arm64/rpi image build died on it). `ETHOS_SKIP_PORT_CHECK=1` skips the
  guard; `ethos-os-release` sets it for the build chroot.

## [2.28.3] - 2026-11-22

### Fixed

- **A stopped package service no longer shows a Python error inside the window.**
  When the loopback service behind a native package was down, the authenticated proxy
  answered with the raw exception (`<urlopen error [Errno 111] Connection refused>`) and
  the app printed it verbatim. It now answers “The <package> service is not responding.
  Start it in Package Center and try again.”, while the real cause still goes to the Logs
  app (`tests/test_package_proxy_error.py`).

### Added

- **A cross-package QA sweep.** `scripts/ethos-qa` audits the whole catalog read-only —
  icons, port ownership (including a live `docker ps` collision check), `min_ethos_version`,
  native-module self-containment, the notification/logging/window-title rules, palette
  scheme, test hooks and catalog copy — and `tests/test_packages_qa_ui.py` opens every
  native package window on a throwaway instance in light and dark, failing on page errors.
  Findings and the repeatable loop: `docs/packages-qa.md`.

## [2.28.2] - 2026-11-22

### Fixed

- **A package install that cannot get its port now says so up front.** Package
  Center binds the package's `ui.port`/`healthcheck.port` before downloading
  anything, so a host that already runs something on that port (another compose
  project, a dev server) no longer ends with the raw
  “Bind for 127.0.0.1:3000 failed: port is already allocated” after the files
  were deployed — it reports `Port 3000 is already used by <container>`.
  Updates are unaffected: the running package owns its own port.

### Changed

- Forgejo (`ethos-git` 1.0.1) publishes its web UI on host port **3005** instead
  of 3000, which collides with common compose projects.

## [2.28.1] - 2026-11-22

### Fixed

- **Package policy: no more false share-write warnings.** A relative volume source (a named volume
  such as `clamav-db:/var/lib/clamav`) was resolved against the core's working directory, which
  normally lives under `/home`, and reported as a read-write share bind without `PUID`/`PGID`. Only
  absolute host paths can be a share bind, so the warning now fires just for those — and the whole
  25-package catalog validates without a single warning.

## [2.28.0] - 2026-11-22

### Added

- **Package Center: container health.** `GET /api/packages/{id}/status` now returns the containers and
  an aggregate `health` from `docker compose ps`, the Installed table shows it next to the project
  status, and a background monitor publishes one warning when a container turns unhealthy or enters
  a restart loop (and one info when it recovers) — a crash loop no longer looks “running”.
- **Package Center: Stable/Beta channel filter.** The catalog carries a `channel`; the window now has
  a channel selector, so the `beta` channel is reachable instead of being a dead API parameter.
- **Explicit consent for unauthenticated ports.** A package whose manifest declares
  `ui.expose: "lan"` with `ui.auth: "none"` cannot be installed or updated until the operator ticks
  “this port has no login” in the confirmation dialog.
- **Catalog: Uptime Monitor (`ethos-monitor`, Uptime Kuma 2.5.12) and FreshRSS (`ethos-rss` 1.30.4).**

### Changed

- **Compose packages run as the EthOS account when they write to shares.** Every `docker compose`
  call exports `ETHOS_SERVICE_UID`/`ETHOS_SERVICE_GID`, manifests can use
  `PUID: "${ETHOS_SERVICE_UID:-1000}"`, and the compose policy warns when a read-write `/mnt` or
  `/media` bind has neither `PUID`/`PGID` nor `user:`. Syncthing uses it, so synced files stay
  editable by the NAS and its users.
- **The install/update disk preflight checks Docker's root too.** Images land in
  `Docker Root Dir`, not in the package store, so a full `/` is now caught before a pull instead of
  after (`ETHOS_PACKAGES_DOCKER_ROOT` overrides the detected path).

### Fixed

- **Domains:** the reverse proxy and its control plane now report container health instead of
  looking healthy while Caddy is dead.
- **Catalog:** every service has a healthcheck where the image supports one; the remaining lint
  warnings for `domains` are gone.

## [2.27.0] - 2026-11-22

### Added

- **Package Center: update notifications.** A background checker refreshes the signed catalog every
  six hours (`ETHOS_PACKAGES_UPDATE_CHECK`, `ETHOS_PACKAGES_UPDATE_CHECK_HOURS`) and publishes one
  Notification Center event per installed package with a newer version; its action opens Package
  Center. Repository failures stay in the log and never affect startup or shutdown.
- **Package Center: app-data lifecycle.** The uninstall dialog has a third, off-by-default checkbox
  that deletes `<DATA_DIR>/packages/data/<id>` (job step `data`) and shows its size in the preview.
  `GET /api/packages/orphans` lists data left behind by packages that are already uninstalled and
  `DELETE /api/packages/orphans/{id}` purges one; the Installed tab shows them under “Unused package
  data”.
- **Package Center: `ui.expose` / `ui.auth`.** A window UI served from the package's own port must
  state whether the LAN can reach it and whether the app brings a login. The detail dialog shows
  it, a loopback-only UI gets an “Open in a new tab” card instead of a dead frame, and an HTTPS
  desktop no longer renders a blank mixed-content iframe.
- **`ethos-pack lint` / `ethos-pack readme`.** Lint fails on unpinned images (`:latest`, `:stable`,
  version-less tags), a compose service without a `restart:` policy, a missing
  `min_ethos_version`, an invalid `ui.expose`/`ui.auth` pair, an index that lags its manifest and a
  stale README catalog table; `readme` regenerates that table from `index.json`.
- **Catalog: two new packages.** Syncthing (`ethos-sync`) for device and cloud-style folder sync,
  and Forgejo (`ethos-git`) for self-hosted Git (web on 3000, SSH on 2222).

### Changed

- **Compose packages declare Docker automatically.** `validate_manifest` (and `ethos-pack build`)
  add `"docker"` to `system_requires`, so Package Center preflights — and can provision — the
  engine before the first `compose up` instead of failing inside the start step.
- **Install and update preflight free disk space** (`ETHOS_PACKAGES_MIN_FREE_MB`, default 2048 MB)
  and answer 507 with the available and required size instead of failing mid-download.
- `ethos-pack build` recomputes the compose hash from the committed file, so editing a compose file
  can no longer leave a stale hash in a signed index.
- Job steps show their real labels (`requires`, `wheels`, `venv`, `sysdeps`, `data`).
- Catalog images are pinned: ClamAV 1.5.5 and nginx 1.27 instead of `:stable` / `:alpine`, and the
  antivirus, welcome and Forgejo/Syncthing containers ship healthchecks.

### Fixed

- Package Center could not reclaim the state every package keeps across reinstalls; it is now
  visible, sized and removable, and a package removed earlier can have its leftovers purged.

## [2.26.1] - 2026-11-22

### Fixed

- **Cameras: a camera's own retention setting is now enforced.** The janitor used
  only the global default, so `record.retention_days` set on one camera (for
  example 3 days on a camera whose RTSP is intermittent) was ignored. Each camera
  is now purged with its own value; the newest run of every camera is always kept.

## [2.26.0] - 2026-11-22

### Added

- **Cameras: continuous recording on single-stream cameras.** A camera without a
  sub-stream URL (Eufy NAS/RTSP and similar) now writes live HLS, the archive and
  the motion frames from one ffmpeg, using a single camera session instead of
  two. Cameras that allow only one RTSP client can record continuously.

### Fixed

- **Cameras: the recording quota is now a free-space budget.** The janitor lets
  recordings grow only into space that keeps `100 − quota_pct` of the volume
  free, so a system disk that already holds other data is never filled by
  camera recordings (previously `total × quota_pct` could exceed free space).

## [2.25.1] - 2026-11-22

### Security

- **Camera stream passwords no longer reach disk logs.** ffmpeg echoes the input
  URL (including `user:password@`) on connection errors; stderr is now drained
  through a redacting writer and the per-run log starts empty. A camera named
  after its URL is masked in the UI, events and notifications.

## [2.25.0] - 2026-11-22

### Added

- **Cameras 2.0 (Surveillance Station).** Continuous or scheduled recording with
  retention and a disk quota, timeline playback with MP4 range export, motion
  zones with per-camera schedules and event snapshots, per-camera viewer access,
  and a `/ws/surveillance` status/event socket. One long-lived ffmpeg per stream
  (`-c:v copy` for H.264) replaces the old "start a process every few seconds"
  motion loop; live view is HLS with an MJPEG fallback.
- Camera stream credentials are now stored AES-256-GCM encrypted and never
  returned by the API; management endpoints are admin-only.

### Changed

- The Cameras window was rebuilt on the shared package shell (rail, summary
  tiles, tables, light/dark tokens) with the `ethos-surveillance` 2.0.0 package.

## [2.24.1] - 2026-11-22

### Fixed

- **`setup_host_tuning.sh` now really switches zram to `zstd`.** The `zram-tools`
  postinst starts `zramswap.service` with its own defaults, so a plain
  `systemctl restart` hit `Device or resource busy` while writing
  `comp_algorithm` and silently left the device on `lz4`. The script stops the
  unit, swaps off and resets `/dev/zram0` first, then verifies the algorithm.
- **`vm.swappiness` is no longer overridden.** The sysctl file is installed as
  `99-zz-ethos-memory.conf`: an older `99-swappiness.conf` (written for the disk
  swap file) sorted after the previous name and won, leaving swappiness at 10.
  Re-running the script removes the legacy file.

## [2.24.0] - 2026-11-22

### Added

- **Optional host memory tuning: `setup_scripts/setup_host_tuning.sh`.** On boxes
  where the 4 GiB swap file fills up completely, this installs zram swap (50 %
  of RAM, zstd), sysctl values tuned for compressed swap, and raises
  `systemd-oomd`'s user-session pressure limit from 50 % to 80 % so a busy
  browser/editor is no longer killed while RAM is still reclaimable. Supports
  `--dry-run` and `--revert`; it is a manual, administrator-run step (no
  sudoers rule, not part of provisioning).
- **Swap-aware container limits.** Documented and applied for `flaresolverr`:
  `memswap_limit` must equal `mem_limit`, otherwise a container's memory limit
  still allows it to fill the host swap (docker defaults to 2× RAM).

## [2.23.1] - 2026-11-22

### Fixed

- **Radarr/Sonarr use the download folder you set.** The qBittorrent API key is
  one NAS-wide credential, not an account, so the integration was reading its own
  empty per-user settings and reporting a folder that does not exist
  (`/home/qb-admin/Downloads`). Grabs are now created in the Download Station
  folder of the admin account — and a `movies`/`tv` category resolves to
  `<download folder>/movies` as an absolute path — so imports land where the
  library expects them. Categories created by Radarr/Sonarr are stored in that
  same settings view instead of a throwaway one.

## [2.23.0] - 2026-11-22

### Added

- **EthOS gets out of the way of the OOM killer.** A memory-pressure guard reads
  `/proc/pressure/memory`, available RAM and swap; on hard pressure offline video
  downloads, video thumbnails, package installs, new downloads and music batch
  jobs pause and the Notification Center says why (recovery resumes them). Every
  ffmpeg/ffprobe child now runs with an address-space cap (3 GiB render, 1 GiB
  probe/camera, 512 MiB thumbnails) and a lower priority, so a runaway encode
  fails with a clear error instead of being the kernel's victim.
- **Memory guards in the service unit**: `MemoryMin=512M` keeps the NAS resident,
  `MemoryHigh=1536M` throttles reclaim, `ManagedOOMPreference=avoid` keeps
  `systemd-oomd` (active on Ubuntu, kills cgroups at 50 % pressure) away from us,
  `OOMPolicy=stop` plus `StartLimitBurst=10` turn a crash into one deterministic
  restart instead of a loop, and `MALLOC_ARENA_MAX=2` trims the RSS of a
  40-thread process.
- **Why did it die?** A marker file now records every start and is removed only
  by a clean stop, so a killed run (OOM, SIGKILL, power loss) is reported once in
  the Notification Center at the next boot.
- **System → Status** shows swap and the pressure level; the health monitor
  alerts on swap exhaustion and on sustained memory stalls (PSI); `/ws/stats`
  feeds every open dashboard from one shared sampler instead of one psutil
  snapshot per tab every two seconds.

### Changed

- Swap, sharing and music stream caches now drop expired entries instead of
  growing with every distinct path/track (guarded by a test).

## [2.22.0] - 2026-11-22

### Added

- **Books on the phone, round two.** The lock-screen progress bar now moves with playback, the
  player shows how much time is left, and a new **Anuluj** / **Ponów** pair manages downloads
  (a failed or evicted file can be retried without deleting the whole title). A finished batch
  reports through the Notification Center.
- **Pobrane titles work without a valid session.** After the 24 h token expires on a phone with no
  network, `/books` opens in an offline-only mode from the saved library; positions queue and sync
  on the next login.
- **Library sorting and a “Skończone” filter**, and the grid renders 60 cards at a time with
  “Pokaż więcej” and lazy, concurrent cover loading — a 20 000-title library no longer stalls the
  phone.
- **Reading gestures**: horizontal swipe inside EPUB chapters, cached locations (reopening a long
  novel is instant) and pinch-to-zoom in PDFs.
- **Books package 1.2.0** (separate signed store): the scan now reads each new audio track's
  duration and extracts the cover embedded in M4B/M4A/MP3 files, so audiobooks show artwork in the
  grid and on the lock screen. The library answers `ETag`/`304`, so an unchanged catalogue is
  revalidated instead of downloaded again.

### Fixed

- **Android Back closes the book sheet, reader and player** instead of leaving the app.
- **Phone and desktop agree on progress** — the phone used a size-weighted percentage while the
  desktop used an even per-track one; both now use the same formula.
- **An evicted download is no longer trusted**: finished files are re-checked against the cache on
  every start, marked missing and offered for retry instead of silently streaming from the NAS.
- **A late progress flush can no longer rewind the position** another device reached; the package
  keeps the newest `updated_at`.
- **Reader settings apply to an open book** (theme, font, size) without closing it.

## [2.21.1] - 2026-11-22

### Fixed

- **Tapping a search result plays the whole list instead of that one track.**
  The player queue now follows whatever list you tapped in — search results,
  a playlist, downloads or radio recents — so next/previous stay in context.
- **A deleted download stays deleted.** Removing a track while it was still
  queueing or streaming could let the worker write the row back a moment later;
  the deletion now wins the race.
- Deleting or cancelling a download no longer blocks the parallel slots, and a
  manual (pinned) download is no longer dropped by the next playlist sync.

### Added

- The player queue can be edited on the phone (remove a track, clear the queue)
  and survives a reload; hardware/back navigation returns to the previous view
  and deep links (`?view=playlist&id=…`, `?view=podcast&id=…`) open it directly.
- Search keeps paging (append-only) and its filters while you scroll, and the
  radio tab lists recently played stations.
- Download progress uses the shared task panel (`progress.css`) instead of a
  music-only copy.

### Changed

- Downloads run four at a time by default (1/2/4/6 selectable), covers are
  fetched only after the audio slot frees up, and progress repaints are
  throttled — a playlist sync is visibly faster on a phone.

## [2.21.0] - 2026-11-22

### Added

- **Videos on the phone now works like the desktop window.** The `/videos` app
  groups episodes into shows with seasons and a *Download season* action, has
  All / Movies / Series / My List tabs with sort and genre, recent-search chips
  and batch select in the default 480p version. The player offers subtitles,
  playback speed (0.5×–2×), cast, and an *up next* card that plays the following
  episode.
- **A downloaded film remembers where you stopped**, even offline: the player
  keeps its position on the device and, with no session and no network, the app
  opens straight into the downloaded library instead of the login screen.
- Download buttons estimate the size and warn before a film that cannot fit on
  the phone is queued.

## [2.20.2] - 2026-11-22

### Fixed

- **A core update no longer ends in a hard kill.** The service now stops within a
  few seconds: systemd signals only the main process, the app itself stops
  package services and video renders, and uvicorn waits at most 10 s for open
  streams (music playback, camera live view, transcoding) instead of hanging
  until the 90 s deadline. Previously the unit reported `Failed with result
  'timeout'`, a queued video export was restarted only to be killed again, and
  the update card was left showing a running job (`stale update job`).

## [2.20.1] - 2026-11-22

### Changed

- **Music downloads are about twice as fast.** Four tracks download at once
  instead of two (Settings → „Równoległe pobierania”: 1/2/4/6), each slot now
  fetches only the audio — the cover is stored afterwards, outside the queue —
  and the download badge repaints at most four times a second instead of on
  every chunk. The NAS proxy also reads 256 KB chunks instead of 64 KB.

## [2.20.0] - 2026-11-22

### Added

- **Books on your phone (`/books` PWA).** The Books package now has an installable phone client with
  the same library, progress and reader settings: audiobooks keep playing with the screen off
  (lock-screen controls, speed, ±skip, sleep timer), EPUB titles open in a paginated reader with
  themes and a table of contents, and PDFs render page by page with zoom. The continuations list,
  search and shared titles come from the package, so desktop and phone stay in sync.
- **Offline downloads of whole titles.** A title downloads into the phone's cache (audiobook tracks,
  EPUB or PDF) with per-file progress, a quota guard and retry; playback and reading then work in
  airplane mode, including seeking inside a chapter. Downloads need HTTPS.
- **Settings → Books on your phone** card that links `/books` next to the Music one.

### Changed

- The EPUB/PDF readers used by the phone app are vendored in the core (`frontend/static/vendor/`,
  same pinned versions as the package), so an installed app can open a downloaded book with no
  network. `THIRD-PARTY.md` lists hls.js, epub.js, JSZip and pdf.js.

## [2.19.1] - 2026-11-22

### Added

- **Music: an offline badge on every playlist.** Playlist cards (Home and Library)
  and the playlist header show how many tracks are already on the phone
  (`✓ 12/12`, `↓ 4/12`) and how many are still queued. It updates while downloads
  run, so you can tell at a glance what will play without the NAS.

## [2.19.0] - 2026-11-22

### Added

- **Videos: 480p · tiny download version, now the default.** A fourth version
  next to Original / 1080p / 720p (`ultrafast`, CRF 30, max 480p — roughly
  0.5 GB/h), so a whole holiday batch fits on the phone. Pick it in
  **Download settings**; the one-tap and multi-select Download use it.

### Fixed

- **Deleting a download that is still preparing/saving now works.** The trash
  cancelled only the local row, so the next 2-second sync brought the film back;
  it now cancels the NAS job too.
- **The downloading film's poster no longer flickers.** Progress repaints the
  existing list rows instead of rebuilding them (the poster is fetched once),
  and an unchanged sync no longer rewrites IndexedDB every 2 s.
- **No more lingering “Tasks 1”** on the Videos home page: the finished global
  progress row is dismissed after a few seconds (the Downloads sheet keeps the
  record).

## [2.18.1] - 2026-11-22

### Changed

- **Music: „Polubione” is a normal playlist.** The heart now writes to a real
  playlist with that name, so liked tracks download to the phone like any other
  playlist; the desktop app still shows the same hearts. Existing likes are
  migrated into the playlist on the next visit and the two views stay in sync.

### Fixed

- Music downloads on the phone resync when the app returns to the foreground or
  the connection comes back, instead of waiting for a full reload.
- A download that was queued when the app was closed resumes on the next start
  instead of being reported as interrupted.

## [2.18.0] - 2026-11-22

### Added

- **Videos: pick many films at once and download them in one go.** Tap
  **Select** in the phone app (`/videos`) or the desktop Video Station window,
  tap the posters (or **Select all**), then **Download · <default version>**.
  Every selected film is queued in the version from Settings — the NAS still
  prepares them one at a time, so a whole holiday batch is one action.

### Changed

- The Videos phone app now loads the saved download default on start, so the
  one-tap Download and the batch Download always show the same version as
  Settings (previously the first download after opening the app used 1080p
  until Settings was opened).

## [2.17.0] - 2026-11-22

### Added

- **Music on your phone (`/music`).** The EthOS Music app is now an installable web app:
  one search for tracks, podcasts, radio, the NAS library and playlists; the full
  player with queue, shuffle, repeat, sleep timer and lock-screen controls; radio with
  HLS; podcasts with resume; likes, playlists and shared playlists. Pin it from the
  browser and it opens like a native app.
- **Offline music.** Every track in a playlist is downloaded to the phone automatically
  and deleted from it when you remove the track from all playlists; podcast episodes
  download on demand. The Downloads view shows storage use and can pause, retry or
  delete a download.
- **Podcast audio proxy** (`/api/music/episode-audio`) so episodes hosted outside the
  NAS can be stored on the phone. Only public hosts pass, every redirect is re-checked,
  the payload is capped and nothing is written to disk.

### Changed

- The EthOS Music Android APK is **retired**. Settings → Updates now links to `/music`
  instead of offering the APK, and the phone app signs in with the normal NAS account
  (no API key).

### Removed

- The Music APK download row and its self-update channel; `/api/app/version?app=music`
  answers 404 with a pointer at the web app. Photos and Video APKs are unchanged.

## [2.16.0] - 2026-11-22

### Added

- **Videos: a real download queue for your holiday.** Films can now be queued
  many at a time; the NAS prepares them one by one and the Downloads list shows
  each stage (**Queued #3 → Preparing 42% → Ready → On this device**) with
  progress, version and cancel/retry. A reload or a closed app no longer loses
  the queue — it reconciles with the NAS instead of saying “interrupted”.
- **Download versions: Original / 1080p / 720p**, with the default chosen once
  in Settings and shared by the desktop Video Station and the `/videos` phone
  app. “Original” copies an H.264 video stream instead of re-encoding it, so a
  film that used to take an hour can be ready in seconds.
- **Video Station (package 2.2.0):** a Downloads page showing the same queue,
  “Save to this computer”, a version picker on the movie page and the download
  default in Settings.

### Changed

- Video downloads stream straight into the phone’s Cache Storage instead of
  buffering the whole film in memory, and the NAS frees each prepared file as
  soon as a device stored it (rolling window of five copies, 40 queued jobs).

### Fixed

- Re-opening Videos showed no download at all even though the NAS was still
  rendering it; the app now restores the real state.

## [2.15.1] - 2026-11-22

### Fixed

- **Videos download on a plain-http address now explains itself.** Offline
  downloads need HTTPS (or `localhost`) because browsers only expose Cache
  Storage in a secure context; the app says so instead of failing silently.
  Streaming and playback still work over plain HTTP.

## [2.15.0] - 2026-11-22

### Added

- **Videos on your phone (`/videos`).** A standalone, installable web app for
  films and shows: the whole library in a phone layout, a fullscreen player with
  screen wake lock, lock-screen controls and resume where you left off. Pin it
  from the browser and it opens like a native app on Android, iPhone and
  desktop.
- **Offline downloads.** Pick 720p, 1080p or the original quality and the NAS
  renders one compact MP4 (H.264 + AAC) that stays on the device. Progress shows
  in the global progress panel, playback and seeking work with no network at
  all, and each account can keep three films for seven days.
- **Videos app icons** generated by `scripts/make_icons.py`, so the installed
  app matches the desktop.

### Changed

- The Android Videos APK now targets **Android TV**; phones install `/videos`
  instead and keep downloads, fullscreen and wake lock.
- Every standalone app (`/notes`, `/videos`, desktop) registers the shared
  service worker itself, and downloaded films are served from Cache Storage with
  HTTP Range support.

## [2.14.1] - 2026-11-22

### Added

- **Sticky Notes 2.0: checklist tasks and reminders.** Notes can become
  checklists with togglable items, due dates and reminders. Search across notes
  and items, pin important notes, archive the rest, and pick one of five colors.
  The package now ships a private venv with Web Push support (VAPID), so a due
  reminder reaches the device even when the tab is closed.
- **A right-edge Sticky Notes ribbon.** Pin the package and enable “Show
  ribbon” in its Settings to get a collapsible tab with quick note/task capture,
  checklist toggles and a jump to the full app. The ribbon reserves a 44 px
  desktop gutter, so icons shift instead of hiding underneath it; it is hidden
  on narrow screens where the mobile app takes over.
- **Installable `/notes` app for phones.** A standalone quick-capture page with
  its own manifest, icons, New note / New task shortcuts and a share target.
  Writes work offline through a bounded queue and replay automatically; the page
  reuses the desktop session and offers the same reminders through Web Push.
- **`ui.ribbon` for pinned native packages.** The package schema validates a
  `ui.ribbon` entry, the core mounts it in a single `#ethos-ribbon-host`, and
  `ctx.setDesktopGutter()` lets a package reserve desktop space. Sticky Notes is
  the reference implementation. Requires Sticky Notes 2.0.0 (EthOS 2.14.1+).

## [2.14.0] - 2026-11-22

### Added

- **Share with other users (view-only).** A new **Sharing** app, a Settings →
  Sharing section and a reusable “Share with users…” dialog let you grant files,
  folders, Photos albums, Video Station folders and Music playlists to named
  accounts or everyone. Recipients can view and stream but never edit, delete or
  re-share; writes stay own-scope, `<DATA_DIR>` and Photos Private items can never
  be shared. Recipients are notified with a targeted “Shared with you” event.
  Photos/Video/Music/Books show a “Shared with me” section. Spec
  `docs/sharing.md`; API `/api/sharing`.

### Fixed

- **Dead Favorites disappear.** Files drops starred folders that no longer exist
  from the sidebar instead of keeping phantom links forever; a favorite on an
  unplugged USB/network volume is kept (dimmed, “not mounted”) and returns when
  the volume comes back. Deleting a folder in Files refreshes the list at once.

## [2.13.3] - 2026-11-22

### Fixed

- **Playback in every browser.** The player now negotiates the audio codec with
  the server: AAC normally, **Opus** when the browser has no AAC decoder in MSE
  (some Chromium/Electron builds) and **video only** — with a short notice — when
  neither is available, instead of dying with “The stream could not be played”.
  The web player also prefers hls.js whenever MSE exists, so Safari and Android
  Chrome no longer fall back to their native player, which treats the bounded
  HLS window as a live stream and fails on any seek outside it.

## [2.13.2] - 2026-11-22

### Fixed

- **Movies that showed a black screen now play.** Dolby Digital Plus tracks
  stored as `5.1(side)` — the usual layout in WEB-DL rips — made ffmpeg write a
  PCE-based AAC track that Chrome refuses to demux
  (`CHUNK_DEMUXER_ERROR_APPEND_FAILED`), so the player showed “The stream could
  not be played” while the server reported a healthy HLS session. Audio is now
  normalised to a standard 5.1/7.1 layout before encoding (HLS and the legacy
  pipe), and an AAC track is only copied in remux when its layout is standard.
  The player logs the real error, retries once and shows the reason with a
  “Try again” button; an encoder that dies mid-session is logged with its ffmpeg
  stderr and its slot is freed immediately.

## [2.13.1] - 2026-11-22

### Fixed

- **10-bit HEVC movies play in the web player again.** VA-API hardware decode
  fed 10-bit frames straight into `h264_vaapi`, which only accepts 8-bit nv12;
  ffmpeg exited with “No usable encoding profile found”, HLS returned 502 and the
  legacy fallback failed with the same error (“The stream could not be played”).
  The hardware path now converts with `scale_vaapi=…:format=nv12`, and HLS
  retries once with libx264 if a hardware encoder still rejects a specific file.

## [2.13.0] - 2026-11-22

### Added

- **Keyless video metadata and posters.** Video Station no longer needs a TMDB
  key: the core now runs a provider chain with Cinemeta (movies and series,
  posters/backdrops/IMDb rating/cast) and TVmaze (official series fallback,
  CC BY-SA), while TMDB remains optional and is preferred when a key is set.
  New `/api/videos/metadata/{status,test,refresh,image}` endpoints, a provider
  selector, per-source health checks, source attribution and a bounded
  automatic metadata fetch after opening the app.
- A versioned metadata cache (`video_metadata_matches.json`, migration from the
  old TMDB cache), a 14-day negative cache, generic artwork caching under
  `metadata_images/` (old `tmdb_images/` still served) and source fields on every
  match (`source`, `source_id`, `source_label`, `source_url`, `imdb_id`).
- **File Manager: extract any archive to a chosen folder.** Extract Here /
  Extract to… in the context menu, every format the backend recognises, split
  archives, encrypted ZIP/7z/RAR through a stdin-only password channel, and a
  one-click install when the archive tool is missing.

### Changed

- TMDB is now an optional quality/localization upgrade rather than a hard
  requirement. Existing `/api/videos/tmdb/*` routes and the `tmdb` response
  envelope remain as compatibility aliases for the Android app and package
  2.0.x; keyless refresh works even from the older package.
- Video Station package 2.1.0 exposes the provider choice, source health,
  “Fetch missing” / “Re-fetch all”, attribution and the optional TMDB key.
  Requires this release (`min_ethos_version 2.13.0`).

### Fixed

- Metadata refresh progress/notifications now report the real
  `titles_matched`/`files_matched` counts instead of always showing zero.

## [2.12.5] - 2026-11-22

### Fixed

- **Desktop context menus stay on screen.** Right-clicking the Trash shortcut in
  the bottom-right corner opened its menu past the window edge, cutting off
  “Refresh count” and “Remove from Desktop”. Menus now flip above/left of the
  pointer and clamp inside the viewport; on narrow screens they cap their size
  and wrap long labels.

## [2.12.4] - 2026-11-22

### Fixed

- **Tasks: one row per OS update job.** Reopening Settings → System (or any
  section re-render) while Ubuntu updates or an EthOS OS image job is running no
  longer stacks another identical task row. The existing row keeps updating in
  the background and reaches 100% even if you leave the System section.

## [2.12.3] - 2026-11-22

### Fixed

- **Enter confirms dialogs again.** Pressing Enter in New Folder, New File, prompt
  and confirmation dialogs now submits the typed value or the action instead of
  closing the dialog and silently doing nothing. Escape still cancels.

## [2.12.2] - 2026-11-22

### Fixed

- **Packages: uninstall finishes cleanly.** The uninstall job no longer fails at
  the cleanup step, so the package disappears from Installed right after the
  progress row reaches 100%.
- **Dialogs: primary buttons are styled again.** Confirm and form dialogs render
  the OK/Restart/Uninstall action with the same radius, padding and hover as every
  other EthOS button; long messages keep their paragraph breaks and scroll inside
  the dialog instead of stretching it off-screen.
- **Restart and Reboot confirmations name the action** (`Restart`, `Reboot`) and
  spell out what happens in two short paragraphs.

### Changed

- **Packages window polish.** The catalog search gets a search icon, category
  filters are pills, cards clamp long descriptions and align their actions, and
  the Sources tab no longer shows the catalog search/filter row. Start, Restart and
  Stop use the shared SVG icon set with accessible labels instead of text glyphs.

## [2.12.1] - 2026-11-22

### Fixed

- **Download Manager: Resume works after the download folder changes.** Tasks
  queued under an old path (for example `/home/qb-admin/Downloads`) are moved
  into the configured download directory when nothing has been downloaded yet,
  instead of failing with `[Errno 13] Permission denied`.

## [2.12.0] - 2026-11-22

### Added

- **Video Station 2.0 playback engine.** New bounded fMP4 HLS sessions
  (`POST /api/videos/hls`, owner-checked playlist/segments, stop endpoint) for
  HEVC/AC3/DTS/MKV on desktop, phones and the Android app, with a 40 s sliding
  window and per-user/global session caps. The legacy `/transcode` pipe stays as
  a fallback.
- **VA-API/QuickSync hardware decode + encode.** The media probe validates both
  tiers with real micro-encodes, captures ffmpeg stderr, pins the render node,
  picks the bitrate from the downscaled target height and caps concurrent
  transcodes. `/api/videos/status` now returns `encoder`, `vaapi`, active
  streams and per-candidate reasons; `/api/videos/info` reports the engine;
  transcode/HLS responses expose `X-Ethos-Mode`/`Encoder`/`Decode`.
- `GET /api/videos/bootstrap` (one walk for config, engine, home, roots, resume
  and My List), a 10 s library walk cache with `truncated`, `DELETE
  /api/videos/resume` (remove from Continue Watching), and a per-user My List
  (`GET/POST/DELETE /api/videos/list`).

### Changed

- Video Station package 2.0.0 uses a full-bleed cinema layout (hero, poster
  shelves, bottom tab bar on phones) and a custom HLS player with hardware
  engine diagnostics; the package needs this release (`min_ethos_version
  2.12.0`).
- Android Video 1.4.0 plays remux/transcode and multi-audio files through HLS,
  restores resume positions everywhere and reports the NAS encoder in stats.

### Fixed

- Video HLS sessions stop cleanly on shutdown/app end and expire abandoned
  sessions (no orphaned ffmpeg processes or disk growth).
- The `/videos` library cache no longer walks the whole tree for every Home and
  Library request.

## [2.11.0] - 2026-11-22

### Added

- **EthOS OS image updates (A/B).** Settings → System checks the signed
  `ethos-os-release` index, downloads the slot-agnostic rootfs artifact with
  SHA-256 verification, and writes it into the standby slot through the new
  `ethos-os-image` root helper. Reboot is a separate, explicit action; the
  image's boot counter and health gate roll a bad slot back automatically. Data
  on the shared `ETHOS-DATA` partition is never touched.
- APIs: `GET /api/system/os-image`, `GET …/status`, `POST …/check`,
  `POST …/download`, `POST …/install`, `DELETE …/download` (admin on mutations).
- UI: **EthOS OS** card with slot state, download/install progress and a
  reboot prompt; single-slot installs show the reflash hint read-only.

### Security

- `ethos-os-image apply` takes no arguments, is allowlisted by provisioning,
  verifies the signed index and image hash itself, resolves the target by
  partition label and **refuses to write the active slot**. It never reboots and
  writes metadata only after `e2fsck` plus a read-only verification pass.

### Upgrade

- `sudo bash setup_scripts/setup_service.sh` once installs/refreshes the helper
  through `deploy/provision.json` (v2.10.0 provisioning). A/B images only; a
  single-slot installation keeps working and shows the reflash guidance.

## [2.10.0] - 2026-11-22

### Added

- **Privileged provisioning from the signed release.** A core update now also
  applies the new root helpers, the exact sudoers rules declared in
  `deploy/provision.json`, the systemd unit and allowlisted
  `/etc/ethos-nas/*.conf` files. After one final
  `sudo bash setup_scripts/setup_service.sh`, releases no longer need a manual
  setup run. Spec: `docs/provisioning.md`.
- `GET /api/system/doctor` reports `system-provisioning` (last applied result)
  and `checkout-writable` (the backend must not be able to modify the checkout).

### Security

- The provisioner runs as root only from the updater (and the installer), takes
  no arguments, is not reachable through sudo, writes a **separate**
  `/etc/sudoers.d/ethos-nas-provided` (the installer's consolidated file is
  never edited), validates it with `visudo -cf`, and restores every replaced
  file on failure.
- It refuses a manifest or helper source owned by, world-writable, or
  group-writable by the service account — a writable checkout would otherwise
  let the backend plant a root helper for the next update. The installer warns
  and the doctor shows `checkout-writable`.

### Changed

- `deploy/ethos-update` now runs `provision` before the restart; the rollback
  path re-provisions the previous release. Old installs without the provisioner
  keep a guarded helper-refresh fallback with the one-time setup hint.

### Upgrade

- Run `sudo bash setup_scripts/setup_service.sh` once to install
  `ethos-provision`. If the doctor reports `checkout-writable`, remove the
  service user from the repository owner's group first
  (`sudo gpasswd -d ethos-nas <owner-group>`) — provisioning fails closed on a
  writable checkout.

## [2.9.0] - 2026-11-22

### Added

- **Download Manager: provider slots and tb7.pl.** A torrent debrid and a
  hoster-link multihoster are now independent slots (Settings → Providers), so
  magnets keep working while premium file-host links go through tb7.pl; tb7
  accounts get Verify with premium/transfer status and its supported-hoster
  list, and `GET /api/downloads/providers` exposes the provider catalogue
  without secrets. Requires the download-manager package 1.1.0.

### Changed

- **Overview / Network / Firewall split.** Overview now paints from the existing
  `/ws/stats` socket (slow HTTP fallback) and shows only the live network rate —
  the duplicate 30-minute chart moved out. Network is a single-pane, read-only
  view (interfaces, connection, throughput); its raw iptables tab and the
  `/api/network/firewall*` endpoints were removed, so Firewall & Access Control
  (UFW) is the only firewall surface. That app is now hidden from non-admin
  accounts, `ufw.service` cannot be started/stopped from Services or System
  Services (403, shown as Protected), and the repeated UFW status markup inside
  Security is shared. Also fixes the Network Interfaces view crashing on a
  missing import.

## [2.8.0] - 2026-11-22

### Added

- **Ubuntu package updates from the UI (Settings → System).** A new rail section
  shows the Ubuntu release and kernel, whether `unattended-upgrades` is active,
  every pending package upgrade (with security tags and the apt origin) and
  installs them with one admin action. Only the current Ubuntu release is
  upgraded: `do-release-upgrade`, snap and package removals are out of scope.
- **Reboot notice.** Kernel/system-library upgrades set `/run/reboot-required`;
  the section shows what needs the restart and offers an explicit **Restart now**
  button (the page waits for the server to stop, then for it to come back).
- **Background update check** (every 24 h, sleeps first) with Notification Center
  events for available updates, a finished install and a pending reboot.
- `GET /api/system/os-update`, `GET /api/system/os-update/status`,
  `POST /api/system/os-update/check` and `POST /api/system/os-update` (admin on
  the two mutations).

### Security

- apt runs only through the new root-owned `ethos-os-update` helper, reachable by
  **two argument-exact sudoers rules** (`check`, `apply`). The web UI can never
  pass a package name, version, URL or command; the helper locks itself, waits
  for the apt/dpkg lock, refuses below 512 MiB free on `/` and uses
  `--force-confdef/--force-confold` so prompts cannot block.
- `--with-new-pkgs` installs kernel updates without `dist-upgrade`: nothing is
  removed, `autoremove` and `purge` are never run.

### Upgrade

- Run `sudo bash setup_scripts/setup_service.sh` once on existing servers to
  install the `ethos-os-update` helper and its two sudoers rules. Until then
  Settings → System and `GET /api/system/doctor` show the setup hint and the
  mutating endpoints answer 409.

## [2.7.0] - 2026-11-22

### Added

- **User management (Settings → Users).** Admins can create a Linux account with
  a home directory and password, set its Samba password in the same step, change
  roles, reset passwords, disable/enable and delete accounts. Deletion can keep
  or remove the home directory and always offers removing the account's EthOS
  data (libraries, trash, wallpaper, favorites, download tasks, share links).
- **Self-service password change** from the topbar user menu
  (`POST /api/auth/password`, current password re-verified by PAM, at most five
  failed attempts per ten minutes).

### Security

- Account status and role are read from `users.json` on every request: disabling
  or deleting an account revokes its existing JWT and API key immediately, and a
  demoted admin loses admin rights without waiting for the 24 h token to expire.
- Deleted accounts keep a tombstone, so revocation survives a failed `userdel`
  retry; system accounts (`uid < 1000`) and the service account are untouchable.
- New accounts get an `ethos-nas` ACL on their home, so per-user file scope works
  from the first login.

### Upgrade

- Run `sudo bash setup_scripts/setup_service.sh` once on existing servers to
  install the new root-owned `ethos-user-accounts` helper. Until then account
  mutations answer 503 with that hint; listing keeps working.

## [2.6.8] - 2026-11-21

### Changed

- **First-run setup no longer asks for a setup code.** The default claim policy
  is now `open`: the wizard shows one form — admin username, password, repeat —
  and nothing to read off a screen. Whoever flashed the image is holding the box,
  so the code was friction without security value on a home network. The image
  ships `ETHOS_SETUP_CLAIM=open` in `/etc/ethos-os/firstboot.env` and the
  first-boot banner only prints a code when the policy asks for one. Set the
  policy to `local` (code only for proxy/public callers) or `code` (always) when
  the box will be reachable from outside before it is claimed — see
  `docs/first-run-setup.md`.

## [2.6.7] - 2026-11-20

### Security

- **Installed packages can no longer bind-mount another package's files** or the
  package store (`installed.json`, `sources.json`). A Compose package may bind
  only `/home`, `/mnt`, `/media` and its own package/data directories — even
  when `DATA_DIR` itself lives under `/home`.

## [2.6.6] - 2026-11-20

### Added

- **Per-user Downloads.** Each account has its own download directory, categories,
  watch folders, RSS feeds and extraction policy. Task lists, bulk actions and the
  qBittorrent API only show or change the caller's tasks.

### Changed

- Engine settings (concurrency, schedule, speed/package limits, debrid
  credentials) stay global and admin-only; the existing downloads config is
  adopted by the admin on upgrade, other accounts start with `<home>/Downloads`.

### Security

- A personal API key can no longer see, pause, delete or re-categorise another
  account's downloads through the qBittorrent-compatible API.

## [2.6.5] - 2026-11-20

### Added

- **Per-user libraries.** Gallery, Music, Videos and Code Editor state is now
  stored per account under `<DATA_DIR>/users/<user>/`: folder lists, private
  PIN, albums, media index, liked tracks/playlists, video resume positions and
  recent projects no longer leak between accounts. On upgrade the existing
  stores are adopted by the admin; every other account starts empty.

### Changed

- **Config backup/export** now includes every per-user store and each account's
  gallery index, and import restores them.

### Security

- A per-user gallery scan runs with the owning account's path scope; a scan
  scheduled from one account can no longer walk another account's folders.
- The music library no longer keeps every account's state in one document.

## [2.6.4] - 2026-11-20

### Security

- **Per-user filesystem scope.** Admins keep full access; every other account is
  limited to its own home plus `/mnt` and `/media` instead of every account in
  `/home`. The EthOS state directory (`<DATA_DIR>`, which stores `users.json` and
  every API key) is never user-facing, even when it lives under `/home`.
- **Media, share links and music settings enforce that scope.** `/api/videos`
  (stream, transcode, info, subtitles, thumbnails), `/api/gallery/meta`,
  `POST /api/share-links` and `POST /api/music/config` accepted paths outside the
  caller's roots. Share links store their creator and re-check the stored path on
  every public request; legacy links keep the old shared roots.
- **qBittorrent API identity.** The SID / API-key caller is resolved to a real
  account, so a personal API key keeps its own path scope; an absolute category
  `savePath` is sanitized instead of only being confined to the download dir.
- **Fail-closed path scope.** A router that forgets `scope_request` now denies
  instead of silently running with admin rights; background workers use
  `path_scope.system_scope()`.

### Fixed

- **Code Editor / Files picker no longer opens at `/`** for non-admins; it starts
  at the caller's first allowed root (admins still start at `/`).

### Added

- `docs/user-isolation.md`, `tests/test_path_scope.py` and an expanded
  `tests/test_security_invariants.py` matrix (user 403 / admin 200).

## [2.6.3] - 2026-11-20

### Fixed

- **The update card advertised an update forever on appliances built from an OS
  image**, even right after updating ("Update available: v2.6.2 · 2d45dff" while
  running exactly that). The image ships a `--depth 1` clone, where
  `git rev-list --count HEAD` returns 1, so the build comparison always saw the
  signed index (build 67) as newer. A shallow checkout now reports no build
  number and the check falls back to the commit sha the index pins.

## [2.6.2] - 2026-11-20

### Fixed

- **Updates failed on appliances built from an OS image** with "signed commit …
  is not present after fetch". The image clones EthOS with `--depth 1`, and a
  released commit is normally an ancestor of the new tip, so a shallow fetch
  moved the tip but never fetched that commit. `deploy/ethos-update` now fetches
  the exact commit, then deepens the clone (`--unshallow`, falling back to
  `--depth=200`) before giving up.

## [2.6.1] - 2026-11-20

### Fixed

- First-run setup: the wizard said "choose the password for *ethosadmin*" while
  the username field right below was editable; it now asks for the admin
  username and password.

## [2.6.0] - 2026-11-20

### Added

- **Pick your own username at first boot.** The setup wizard now has a username
  field, pre-filled with the image's `ethosadmin`. The root helper renames the
  account in place (`usermod -l` + home move + `groupmod`), so the uid, sudo
  groups and home contents survive and the appliance keeps exactly one admin.
  Names are validated against useradd's portable alphabet and refused if
  reserved or already taken.

## [2.5.0] - 2026-11-20

### Changed

- **First-run setup no longer demands a code on your own network.** The claim
  code still exists — without it the first browser to reach a fresh appliance
  could set its admin password — but the image now records a policy: with
  `local` (the default) anyone on the appliance's LAN claims with just a
  password, while requests arriving through a reverse proxy or from a public
  address still have to type the code printed on the screen. `code` enforces it
  everywhere, `open` drops it entirely. The wizard hides the field when it is
  not needed, and `GET /api/setup/status` reports `code_required` per caller.

## [2.4.1] - 2026-11-20

### Fixed

- First-run setup: the "EthOS is set up" notification was silently dropped —
  the claim handler imported the notification helper from a module name that
  does not exist, and the surrounding `try` swallowed the ImportError.

## [2.4.0] - 2026-11-20

### Added

- **First-run setup.** A freshly flashed EthOS OS appliance can be claimed in
  the browser: open `http://ethos-nas.local:9000`, type the setup code shown on
  the appliance's screen and choose the admin password. Until now the only way in
  was an HDMI keyboard and a randomly generated console password. The wizard
  signs you in immediately and the code stops working afterwards. Image side: a
  new `deploy/ethos-set-password` root helper does the `chpasswd` — the API stays
  unprivileged. See `docs/first-run-setup.md`.

### Security

- `/api/setup/status` and `/api/setup/claim` are public by necessity (a fresh
  appliance has no account). They answer only while
  `/etc/ethos-nas/setup.json` exists without `claimed_at`, are rate-limited to
  five failures per address per ten minutes, and never return or log the setup
  code. The helper refuses every account except the one recorded in that file.

## [2.3.15] - 2026-11-20

### Fixed

- Packages: installing again after a failed start no longer stops with “Package
  directory already exists”. A leftover directory the service user cannot delete is
  moved into `.backup/` and the install continues; uninstall and update rollbacks use
  the same recovery.

## [2.3.14] - 2026-11-20

### Fixed

- Files: video thumbnails are generated reliably again without hammering the CPU.
- Files: only one video stream runs at a time — thumbnail work yields to active
  playback, so playback no longer stutters.

## [2.3.13] - 2026-11-18

### Added

- Packages: **Update all** — every pending update runs sequentially, each with its
  own rollback, instead of one failed package blocking the rest.

Earlier releases were not maintained as a changelog; the notes for each version
live in `releases/index.json` and the full history in `git log`.
