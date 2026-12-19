# Audit Log (#147)

Unified, admin-only security trail: who logged in (or failed), deleted files and
changed sharing — with filters and retention. Before #147 these facts were
scattered (ad-hoc `deletion_log.json`, in-memory login throttles, silent
`sharing.json` mutations) and no UI existed.

## Data model

`<DATA_DIR>/audit.json` via `services/json_store.py` (schema version 1):

```json
{ "version": 1, "events": [
  { "id": "a9d7a6e7bda8", "ts": "2026-12-19T18:04:22+00:00",
    "user": "marcin", "action": "login", "target": "session",
    "detail": "password", "ip": "192.168.50.1" }
]}
```

- `id` — 12-hex uuid prefix; `ts` — ISO-8601 seconds, UTC.
- Caps: newest **5000** events (`MAX_EVENTS`), **90 days** (`RETENTION_DAYS`).
  `audit_service.sweep()` trims age + cap at startup (main lifespan) and on demand.
- Write paths never raise — an audit failure must not break login/delete/share.

## Actions recorded

| Action | Source | Notes |
|---|---|---|
| `login` | `routers/auth.py` | password or api-key success; target `session` |
| `login_failed` | `routers/auth.py` | PAM/API-key failure; **never records the password** |
| `file_delete` | `services/files_service.py` | hard-delete worker (batched) + trash purge (per item, item owner) |
| `share_create` / `share_update` / `share_revoke` | `services/sharing_service.py` | target `kind:resource`, detail = recipients |

## API

`GET /api/audit` — **admin only** (`APIRouter(dependencies=[Depends(require_admin)])`).

Query params: `user`, `action`, `q` (case-insensitive substring over
target/detail/action), `limit` (0–5000, default 500, `0` = no limit), `offset`.
Response follows `docs/api-conventions.md`: `{events, total, limit, offset}`,
newest first. There is deliberately **no** public record endpoint — events are
written by services only.

## Frontend

`static/apps/audit.js` — single-pane shell app (`mountShell`, rail false),
registry id `audit`, admin-only via `APP_MIN_ROLE`. Filters: free-text search,
user, action select. Table: Time / User / Action / Target / Detail with
`data-testid`s; all values escaped. Icon: clipboard-check glyph + green gradient
(`core/app-icons.js`).

## File map

- [x] `backend/services/audit_service.py` — store, record/record_batch/list_events/sweep
- [x] `backend/routers/audit.py` — admin-only GET
- [x] `backend/main.py` — mount + startup sweep
- [x] `backend/routers/auth.py` — login / login_failed hooks
- [x] `backend/services/files_service.py` — hard-delete + trash-purge hooks (replaces ad-hoc `deletion_log.json`)
- [x] `backend/services/sharing_service.py` — share_create/update/revoke hooks
- [x] `backend/routers/packages.py` — `APP_REGISTRY_KEYS` += `audit`
- [x] `frontend/static/apps/audit.js` + registry/app.js/app-icons/desktop-layout wiring
- [x] `tests/test_audit_api.py` — 12 checks (authZ, hooks, filters, cap, sweep)
- [x] `tests/test_app_ui.py` — `audit.js` registered in SHELL_APPS

## Status

- [x] Backend store + API + hooks
- [x] Frontend app + guards
- [x] Tests green locally (test_audit_api 12/12, test_app_ui, test_app_visibility,
      test_desktop_trash, test_sharing_api)
- [x] QA VM level-1 gate — 16/18 passed, 1 skip; `test_packages_qa_ui` fails
      identically on clean HEAD (pre-existing env issue → #178)