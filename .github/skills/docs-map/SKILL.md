---
name: docs-map
description: "Find the spec, guard test and skill for an EthOS NAS domain before changing code. Use when you need 'where is this documented?', which doc governs a router/app/feature, which test enforces it, or when a change touches an area whose spec you have not read yet."
argument-hint: "The domain, file or feature you are about to change"
---

# Docs map — find the spec before changing code

Truth lives in three layers: `AGENTS.md` (hard rules), `docs/<feature>.md` (spec + status
checkboxes), `tests/test_*.py` + `scripts/check_*.py` (executable guards). This skill maps a
domain to its docs, guard and skill so you do not grep blindly.

## Core platform

| Domain | Doc | Guard / test | Skill |
|---|---|---|---|
| Architecture, routers, module layout | `docs/architecture.md` | `scripts/check_boundaries.py` | — |
| API conventions, errors, pagination | `docs/api-conventions.md` | `tests/test_router_smoke.py` | `add-api-endpoint` |
| Logging (events.jsonl, viewer, retention) | `docs/logs.md` | `tests/test_logging_ui.py`, `scripts/check_logging.py` | `logging-ui` |
| Notifications (toast/sheet/bell, emit_event) | `docs/notifications.md` | `tests/test_notification_ui.py` | `notification-ui` |
| App window shell / design system / UI rules | `docs/app-ui.md` | `tests/test_app_ui.py` | `app-ui` |
| JSON stores, schema, migrations | `docs/architecture.md`, `docs/state-store*` | `tests/test_stores.py`, `tests/test_store_migrations.py` | `state-store` |
| Service user, file ownership, ACLs | `docs/service-user.md` | `tests/test_security_invariants.py` | `security-invariant-review` |
| Path scope, user isolation, sharing | `docs/sharing.md`, `docs/user-isolation.md` | `tests/test_sharing_api.py`, `tests/test_path_scope_sharing.py` | `security-invariant-review` |
| Auth / roles / PAM / JWT | `docs/user-management.md`, `docs/first-run-setup.md` | `tests/test_security_invariants.py` | `add-api-endpoint` |
| Firewall, autoban, VPN, hardening | `docs/firewall-access-control.md`, `docs/vpn.md`, `docs/server-hardening.md` | `tests/test_firewall*`, `tests/test_vpn*` | `security-invariant-review` |
| Backend security audit checklist | `docs/audit/` | `scripts/check_*.py` | `security-invariant-review` |

## Packages and releases

| Domain | Doc | Guard / test | Skill |
|---|---|---|---|
| Package manifests, compose, signing, catalog | `docs/packages.md`, `docs/app-store.md` | `scripts/check_core_deps.py`, `scripts/ethos-pack`, `tests/test_package_*.py` | `add-package` |
| Packages QA UI / findings | `docs/packages-qa.md` | `tests/test_packages_qa_ui.py` | `add-package` |
| Updates, signed index, updater | `docs/updates.md` | `tests/test_update_helper.py` | `release`, `release-core-update`, `release-tag-changelog` |
| QA VM gate | `docs/vm-testing.md` | `tests/test_vm*` | `qa-vm` |
| Android APKs | `docs/` (moments/video) | `/api/app/version` | `release-android-apk` |
| Dev flow, gates, skills | `docs/development-flow.md` | `scripts/ci_fast.sh` | `verify-changes` |

## Apps — desktop, PWA, media

| Area | Docs |
|---|---|
| Files, trash, disk cleaner, sorting, archives | `docs/file-manager.md`, `docs/trash.md`, `docs/desktop-trash.md`, `docs/disk-cleaner.md`, `docs/file-sorting.md`, `docs/archive-extract.md` |
| Notes PWA, sticky notes | `docs/notes-pwa.md`, `docs/sticky-notes.md` |
| Videos PWA / video station / metadata | `docs/videos-pwa.md`, `docs/video-station.md`, `docs/video-metadata.md` |
| Music PWA, catalogs, radio, downloads, search | `docs/music-pwa.md`, `docs/music-catalogs.md`, `docs/music-radio.md`, `docs/music-downloads-progress.md`, `docs/music-search.md`, `docs/music-ux.md` |
| Photos, gallery, share links | `docs/photos-fixes.md`, `docs/photos-ui-redesign.md`, `docs/share-links.md`, `docs/gallery-static-cleanup.md` |
| Books PWA, docs | `docs/books.md`, `docs/books-pwa.md` |
| Download station, providers, Sonarr | `docs/download-station.md`, `docs/download-providers.md`, `docs/sonarr-download-station.md` |
| Media server packages | `docs/media-server-packages.md` |
| Terminal (web + PWA), agents | `docs/terminal.md`, `docs/terminal-pwa.md`, `docs/agent-chat.md` |
| Code editor, git tools | `docs/code-editor.md`, `docs/git-diff-tool.md`, `docs/editor-git-pro.md`, `docs/editor-git-cross-user.md` |
| Kanban, pipelines | `docs/kanban.md`, `docs/pipelines.md` |
| VMM, provisioning, OS images | `docs/vmm.md`, `docs/provisioning.md`, `docs/os-updates.md`, `docs/os-image-updates.md` |
| Backup, storage, Samba | `docs/backup.md`, `docs/storage-usb.md`, `docs/samba-shares.md` |
| Progress UI | `docs/progress-ui.md` |
| Plugins/agent features, apps overview | `docs/agent-chat.md`, `docs/apps.md`, `docs/apps-improvements.md`, `docs/domains.md`, `docs/ops.md`, `docs/pipelines.md` |

## How to use

1. Find the row that matches the code you will touch; read the doc named there (grep for the
   section you need — the docs are long).
2. Open the guard test next to it: tests are the executable half of the spec. If you change an
   invariant, extend that guard in the same commit.
3. Load the skill from the last column (only if it differs from the task you already loaded).
4. If a doc does not exist yet for a new feature, create `docs/<feature>.md` with the
   plan/file-map/status checkboxes (skill `feature-doc`) before coding.

## Rules

- Never rely on memory of a doc's wording — re-read the lines you cite (`path:line`).
- `TODO.md` is frozen closed-item history; the backlog is Forgejo issues (skill `work-issue`).
- `.github/skills/*` is mirrored by the `.agents/skills` symlink; a new skill dir needs a row in the
  `AGENTS.md` Skills table (`tests/test_skills_index.py` enforces both).
