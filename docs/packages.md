# Packages — spec & publishing guide

A NAS-style add-on system: signed static repositories, compose-only packages, job-based
install/update/uninstall, and a catalog UI with trust indicators.

Verified against the code on 2026-11-22.

## File map

| What | Where |
|---|---|
| Router (`/api/packages`) | `backend/routers/packages.py` |
| Schema/version rules | `backend/services/package_schema.py` |
| Signed repository fetch/verify | `backend/services/package_repo.py` |
| Compose policy | `backend/services/compose_policy.py` |
| Host GPU probe | `backend/services/gpu_host.py` |
| GPU override fragment | `backend/services/package_gpu.py` |
| Job registry | `backend/services/package_jobs.py` |
| Installer/state machine | `backend/services/package_installer.py` |
| Offline wheelhouse | `backend/services/package_wheels.py` |
| venv runtime + supervisor | `backend/services/package_runtime.py` |
| Versioned stores + migration | `backend/services/packages_store.py` |
| Frontend app | `frontend/static/apps/packages.js` |
| Repo tooling | `scripts/ethos-pack` |
| Tests | `tests/test_package_logic.py`, `test_package_repo.py`, `test_pack_cli.py`, `test_packages_api.py`, `test_package_runtime.py` |

## Hard rules

- **Self-contained package / thin core.** Everything app-specific belongs in the package: UI,
  service/engine, private venv/wheels, package-specific state under `<DATA_DIR>/packages/data/<id>`,
  schedules/automation, icons and scripts. EthOS core stays as thin as possible — only shared
  platform/security invariants and generic APIs belong there; do not add a package-specific
  router, endpoint, store, dependency or core-baseline apt tool for one package. Packages call
  documented HTTP APIs with the caller's JWT, never import core Python or change the core venv;
  host tools are declared in `system_requires`. Policy and boundary table: `docs/app-store.md` →
  “Thin core / self-contained packages”.
- **Compose-only for new packages.** Lifecycle scripts (`preinst`/`postinst`/`prerm`/`postrm`) are
  rejected for installs. Use compose plus declarative `files[]`.
- **Three runtimes.** `runtime: "compose"` deploys a Docker Compose project;
  `runtime: "venv"` builds a private virtualenv inside the package directory from an **offline
  wheelhouse**; `runtime: "files"` is a declarative bundle with no service at all (a native UI or
  assets). The runtime is inferred when omitted: compose file → `compose`, otherwise `files`.
  The core venv is never modified and no package ever reaches PyPI at install time.
- **The compose project is the package id.** The installer runs `docker compose -p <id>`, so the
  stack is listed in the Docker app's **System** section with the `ethos-` display prefix
  (`domains` → `ethos-domains`, already-prefixed ids like `ethos-antivirus` unchanged).
  The prefix is display-only — Up/Down/Destroy still use the real project name.
- Every remote URL is HTTPS (loopback HTTP is allowed only in isolated tests via
  `ETHOS_PACKAGES_ALLOW_INSECURE`/`ETHOS_PACKAGES_ALLOW_PRIVATE`).
- A **pinned** source must have an Ed25519 public key; unsigned sources may be added only as
  `trust: "unverified"`.
- The trust chain is: index signature → `manifest_sha256` → compose/files sha256.
- Package data lives under `<DATA_DIR>/packages/apps/<id>/`; reserved ids (`packages`, `trash`,
  `snapshots`, …) are rejected.
- Install/update/uninstall/source mutations are admin-only.

## Repository layout

```
repo/
├── index.json
├── index.json.sig            # detached Ed25519 signature over the raw index bytes
└── <package-id>/
    ├── manifest.json
    ├── docker-compose.yml    # optional if the package is files-only
    └── ...files referenced by manifest.files[]
```

## `index.json` (schema 2)

```json
{
  "schema": 2,
  "name": "Community packages",
  "publisher": {"name": "SyncHot", "key_id": "ab12cd34"},
  "generated_at": "2026-11-12T12:00:00+00:00",
  "packages": [
    {
      "id": "uptime-kuma",
      "name": "Uptime Kuma",
      "version": "1.0.0",
      "description": "Uptime monitor",
      "icon": "📈",
      "icon_url": null,
      "category": "monitoring",
      "author": "SyncHot",
      "homepage": "https://github.com/louislam/uptime-kuma",
      "license": "MIT",
      "channel": "stable",
      "requires": [],
      "screenshots": [],
      "changelog": "Initial release",
      "manifest_url": "https://…/uptime-kuma/manifest.json",
      "manifest_sha256": "64 hex chars",
      "size_bytes": 12345,
      "added_at": "2026-01-01T00:00:00+00:00",
      "updated_at": "2026-11-12T12:00:00+00:00"
    }
  ]
}
```

## `manifest.json` (schema 2)

```json
{
  "schema": 2,
  "id": "uptime-kuma",
  "name": "Uptime Kuma",
  "version": "1.0.0",
  "description": "Uptime monitor",
  "icon": "📈",
  "category": "monitoring",
  "author": "SyncHot",
  "license": "MIT",
  "compose": {"url": "https://…/docker-compose.yml", "sha256": "64 hex chars"},
  "files": [
    {"url": "https://…/config.example.json", "sha256": "64 hex chars", "path": "config.example.json", "mode": 420}
  ],
  "ui": {"scheme": "http", "port": 3001, "path": "/"},
  "healthcheck": {"scheme": "http", "port": 3001, "path": "/"},
  "requires": [],
  "conflicts": [],
  "capabilities": ["compose"],
  "system_requires": [],
  "screenshots": []
}
```

- `compose` may be omitted only if `files` is non-empty.
- `files[].path` is relative and must stay inside the package directory.
- `ui` enables the “Open UI” action; `healthcheck` is reserved for a later probe.
- Two UI modes:
  - `{"mode": "window", "scheme": "http", "port": 3001, "path": "/"}` — the
    standalone service is embedded in an EthOS window (iframe). The port must be reachable
    **from the browser**: the frame loads `http://<nas>:<port>` directly, so EthOS cannot
    authenticate it. Two extra keys make that explicit:
    - `ui.expose` — `"loopback"` (default) or `"lan"`. Only `"lan"` is embedded; a loopback
      UI gets an “Open in a new tab” card instead of a dead frame, and Package Center says so
      in the detail dialog.
    - `ui.auth` — `"package"` (the app has its own login) or `"none"` (it does not). Required
      whenever `expose` is `"lan"`, so shipping an unauthenticated panel on the LAN is a
      deliberate, visible decision.
    - `ui.embed` — `false` when the app refuses to be framed (`X-Frame-Options`/`CSP
      frame-ancestors`, as Jellyfin and Plex do). The window then shows the “Open this UI in a
      browser tab” card with the reason instead of a permanently blank pane: a blocked iframe
      fires no event, so the browser cannot be asked. Default `true`; `window` UIs only.
    - **A busy port is re-mapped, not fatal.** The compose file is signed, so the
      published port cannot be edited — but it can be *overridden*. When
      `ui.port` (or `healthcheck.port`) is already taken on the host — another
      compose project, a dev server, a leftover container — the installer picks
      a free port nearby, writes `docker-compose.override.yml` next to the package
      compose file with `ports: !override` (Compose ≥ 2.24 replaces the list
      instead of appending) and records the effective port in the package record
      (`ui.port`, `healthcheck.port` + `port_remap: {from, to, reserved}`). The
      window iframe, the package proxy and health probes read the record, so
      everything follows automatically; the container keeps listening on its own
      port and only the host side changes. A recorded remap is sticky across
      updates, so the URL the user opened keeps working. `runtime: "venv"`
      packages get the same treatment (#375): EthOS starts the process itself,
      so when `python.port` is busy it launches on a free port nearby instead
      and records `python.port` + `port_remap: {from, to, reserved}` (sticky
      across updates, skipping ports reserved by other packages). Only native
      packages still fail with “Port 3000 is already used by <container>”.
      Implementation: `services/package_ports.py` + `_port_plan` in
      `services/package_installer.py` (compose) and `plan_service_port` in
      `services/package_runtime.py` (venv).
      If the port is lost later (a boot race with another compose project),
      Package Center's **Repair ports & devices** action
      (`POST /api/packages/<id>/repair-ports`, admin) re-plans the mapping,
      rewrites the override (including any GPU passthrough — see
      “Hardware transcoding”) and recreates the service; the detail dialog shows
      the recorded `port_remap` so the effective port is never a surprise.
    When EthOS itself is served over HTTPS, the browser blocks an `http` frame (mixed content);
    the window then offers the tab-only card instead of a blank pane.
  - `{"mode": "native", "entry": "frontend/app.js"}` — the entry module is loaded
    directly into the EthOS window (no iframe, no required port). `entry` must be listed in
    `files[]` and export `render(container, ctx)`. The module must be self-contained (the loader
    imports it as a blob module, so relative imports are not available). Available context:
    `ctx.pkg`, `ctx.apiFetch`, `ctx.apiJsonFetch`, `ctx.notify`, `ctx.notifications`,
    `ctx.log(level, message, detail)` / `ctx.logger.{debug,info,warn,error}`, `ctx.proxy(path, options)`,
    `ctx.pickFile(opts)`, `ctx.pickFolder(opts)`, `ctx.reload()`, plus the shared UI helpers
    `ctx.progress.startTask`, `ctx.modal.{confirm,alert,form}`, `ctx.escape.{html,attr,js}` and
    `ctx.share.open({kind, resource, label})` — the one “Share with other users” dialog
    (`kind` is `path`, `album` or `playlist`; spec `docs/sharing.md`).
    Using those keeps native packages on the same progress panel / accessible modals as core apps.
    `ctx.notifications` is the **only** allowed notification surface — `toast(message, kind)`,
    `emit({kind, title, message, action})` (persisted, `source="pkg:<id>"`) and `open(filter)`.
    A package-local toast/panel/badge/history is a review blocker
    (see `docs/notifications.md`).
    `ctx.log` is the only logging surface: the server verifies `pkg.id` and stores the row as
    `app="pkg:<id>"` in the unified Logs app (`docs/logs.md`). Package **backend** logs go to
    stdout/stderr and appear in the Logs app grouped by the compose project (= package id). A
    package-local log viewer, history list or log file is a review blocker.
    The pickers accept
    `{title, startPath, roots, acceptLabel}`; `roots` restricts browsing to those absolute paths
    (e.g. `['/home','/mnt','/media']`) and cannot be escaped via parent navigation.
  - Native modules require a **pinned, signed source**; their code runs in the EthOS origin, so only
    install them from publishers you trust. A package that needs a service sets `ui.port`; calls go
    through the authenticated `/proxy/` endpoint (GET, POST, PUT, PATCH and DELETE are forwarded),
    so the service can stay bound to loopback.
  - **Right-edge ribbon (`ui.ribbon`).** A pinned native package may opt into a desktop ribbon:
    `"ui": {"mode": "native", "entry": "frontend/app.js",
    "ribbon": {"entry": "frontend/ribbon.js", "title": "Sticky Notes"}}`. The ribbon entry must be
    listed in `files[]` and export `mount(host, ctx)` (or a default function); it may return a
    cleanup function. The core mounts **one** ribbon in `#ethos-ribbon-host` (`z-index: 950`, hidden
    below 900 px), gives it the same authenticated proxy/notification/log services as a native
    window plus `ctx.openApp(appId)` and `ctx.setDesktopGutter(px)`, and unmounts it when the
    package is uninstalled or the setting is disabled. The package owns all visuals; it must not
    create a second fixed host or cover the Notification Center. `setDesktopGutter(44)` makes
    `registry._gridGeometry` shift the rightmost desktop icon column via
    `--desktop-right-gutter`. Reference implementation: `ethos-sticky-notes` (`frontend/ribbon.js`,
    `docs/sticky-notes.md`). `ui.ribbon` requires `min_ethos_version` ≥ 2.14.1.
  - **Window shell.** Native UIs reuse the EthOS AntiVirus layout and tokens — 218 px rail with a
    text-only nav, panel/table/summary building blocks, one status line and the shared
    `ctx.progress`/`ctx.modal` helpers. The exact rules live in `ethos-packages/AGENTS.md` →
    “Native package UI shell (mandatory)”. Do not ship a one-off visual language.
  - **Both themes are mandatory.** Native modules follow `<html class="light|dark">` (and any runtime
    toggle); window/port UIs get `?theme=light|dark` appended to the iframe URL (also used by
    “Open in new tab”) and are reloaded when the EthOS toggle changes, falling back to
    `prefers-color-scheme`. See the packages repo's `.github/skills/package-theme/SKILL.md`.
    Native modules style with **their own palette tokens** (≥ 8 variables, light base +
    `:root.dark` override): EthOS host variables (`--text-*`/`--surface-*`/`--bg-*`) or a literal
    palette *instead of* own tokens is contract drift — QA sweep S16 (`scripts/ethos-qa static`)
    enforces it. Rule: the packages repo's `.github/skills/package-ui/SKILL.md` →
    “Theme vocabulary — one rule, no drift”.
  - **The window header and taskbar use the manifest identity.** EthOS renders `manifest.name` and
    `manifest.icon_url` in the package window title and taskbar entry (image with the emoji as
    fallback). `name` must be the human-readable product name, never the package id; native modules
    must not override the window title themselves.
- `icon_url` is optional; when present it is used by Packages **and** the desktop / App Drawer
  (the public `/api/packages/desktop-icons` endpoint exposes only absolute HTTPS URLs). `icon`
  (emoji) remains the fallback when no image is set.
- `screenshots` is an optional list of preview images shown in the Package Center detail dialog
  (`frontend/static/apps/packages.js`). Rules: **HTTPS URLs only** — non-HTTPS entries are dropped
  by the catalog/detail endpoints — and at most **8** are kept. The detail view renders them
  through the icon proxy (`/api/packages/icon?url=…`) because the strict CSP (`img-src 'self'`)
  blocks direct loads from raw.githubusercontent.com; each thumbnail still links to the original.
- **Screenshot hosting convention** (same as `icon_url`): commit the PNGs in the `ethos-packages`
  repo under `<pkg>/screenshots/<file>.png` and reference them as
  `https://raw.githubusercontent.com/SyncHot/ethos-packages/main/<pkg>/screenshots/<file>.png`.
  Never hotlink external hosts — the URL must stay on the signed repository's raw path.
- A non-null `scripts` object is rejected with “Lifecycle scripts are not supported for new installs”.

### Package dependencies (`requires`)

`requires` lists **package ids** that must be installed before this one (ethos-packages#225):

```json
{ "id": "ethos-music", "requires": ["ethos-music-engine"] }
```

- Entries are package ids from the same repository — never URLs, never host software
  (that is `system_requires`). The installer resolves them recursively before deploying
  (`package_installer._ensure_requires`, max chain depth 5); a cycle at install time is
  refused with 409.
- `ethos-pack lint` rejects a manifest whose `requires` names an **unknown package id**,
  references the package itself, is not a list of strings, or closes a **cycle** — the cycle
  error names the packages involved (`dependency cycle: a -> b -> a`).
- `ethos-pack order --repo DIR` prints the whole catalog in **topological install order**
  (deterministic Kahn sort: dependencies first, ties broken lexicographically) — the queue
  operators and CI use to install or audit packages dependency-first.

### Install-time settings (`settings`)

A compose package may declare values the user fills in when installing (an
administrator login, a password, an external host). Package Center renders one
field per setting in the install dialog and the same list is editable later from
**Installed → Settings**; EthOS stores the values with the package record
(`packages/installed.json`) and hands them to `docker compose` as environment
variables for `${VAR}` interpolation, so the signed compose file stays fixed.

A setting that is `required` **and has no default** (a fresh login password, an
API token) cannot be guessed, so the card's **Install** button opens that dialog
instead of installing blind — otherwise the install fails with the raw label
(“Password (at least 8 characters) is required”). The dialog validates the same
rules the server does (required, `min_length`) before it starts the job, and
packages whose settings all have defaults still install in one click.

```json
"settings": [
  {"key": "admin_user", "env": "GF_SECURITY_ADMIN_USER", "label": "Admin login",
   "default": "admin", "required": true, "max_length": 40},
  {"key": "admin_password", "env": "GF_SECURITY_ADMIN_PASSWORD", "label": "Admin password",
   "type": "password", "default": "admin", "required": true, "min_length": 5, "max_length": 128}
]
```

```yaml
environment:
  GF_SECURITY_ADMIN_USER: "${GF_SECURITY_ADMIN_USER:-admin}"
  GF_SECURITY_ADMIN_PASSWORD: "${GF_SECURITY_ADMIN_PASSWORD:-admin}"
```

- `key` matches `^[a-z][a-z0-9_]{0,31}$`, `env` matches `^[A-Z][A-Z0-9_]{0,63}$`; at most 16 fields.
- `type` is `text` or `password`. A password value is never returned by the API: the record keeps
  it and the form shows only “stored — leave blank to keep”.
- `required` values must be non-empty; `min_length`/`max_length` (1–4096) are enforced at install
  and on every change, and a `default` must satisfy them.
- `env` names starting with `ETHOS_`, `DOCKER_`, `COMPOSE_`, `LD_`, `PYTHON`, `BASH`, `PERL`,
  `RUBY` or `GIT_` are rejected — they would redirect the Docker client or EthOS itself.
- Values are strings. On `POST /api/packages/{id}/settings` an omitted key keeps the stored value
  (that is how a password stays secret); on install an empty value falls back to the manifest
  default. The endpoint merges the values and recreates the service
  (`up -d --force-recreate`) because a plain restart keeps the old environment.
- Always give the compose variable a fallback (`${VAR:-fallback}`): the `docker compose config`
  probes used during uninstall/cleanup read images without the settings environment.
- Settings take effect when the container starts. An app that consumes a value only on its first
  boot (Grafana's admin account, for example) must document that changing a setting later does not
  rewrite an existing database; it can still be reset in the app itself.
- Updates keep stored values for keys the new manifest still declares and drop the rest.

### Data folder (`data`)

A compose package can let the admin choose where its data lives. Declare the container path and
mount `${ETHOS_PACKAGE_DATA_DIR}` there instead of a named volume:

```json
"data": {"mount": "/var/lib/grafana", "label": "Grafana data folder"}
```

```yaml
volumes:
  - "${ETHOS_PACKAGE_DATA_DIR}:/var/lib/grafana"
```

- EthOS always sets `ETHOS_PACKAGE_DATA_DIR` for a package that declares `data`. The default is
  `<DATA_DIR>/packages/data/<id>` — a folder named after the package — and it survives an uninstall
  unless the operator ticks “delete package data”.
- The install dialog and **Installed → Settings** offer a folder field. The chosen path is stored as
  `data_dir` in the package record and must be absolute, under `/home`, `/mnt`, `/media` or the
  EthOS data root, and never a root itself, `DATA_DIR` itself or the package installation area.
- Changing the folder recreates the service on the new path and **does not move files**: stop the
  package, move its files with the Files app, then change the folder. Starting with an empty folder
  is how a package “resets” its data.
- `GET /api/packages/{id}/settings` (admin) returns the effective folder and the default; the
  general `GET /api/packages` list never exposes host paths.
- **Global default (Settings → Packages).** An admin can pick the root for *new* compose packages
  that declare `data` (for example `/mnt/SharedDrive/ethos-packages`); each new package then gets
  `<root>/<id>`. Installed packages keep the absolute `data_dir` recorded with them, so changing
  the default never moves existing data. It is stored in `packages/settings.json` and served by
  `GET`/`PUT /api/packages/settings` (admin). The built-in root stays `<DATA_DIR>/packages/data`.
- Named volumes remain fine for scratch data; use `data` for the state a user cares about. A package
  migration from a named volume must document how to copy the old volume first (Grafana 1.2.0 does).
- Images that run as a fixed non-root user cannot write to a folder owned by the EthOS service user.
  Declare that user in the manifest (`"data": {"mount": "/var/lib/grafana", "uid": 472, "gid": 0}`)
  and EthOS grants it `rwx` with a POSIX ACL (plus a default ACL for new files) — no world-writable
  folder. Without `setfacl` on the host the folder falls back to 0777 so the service still starts
  (logged as a warning). The ACL is re-applied on install, update, a settings save, package
  start/restart and port repair, so an existing install repairs itself on the next start.
- **The backup service must be able to *read* the data folder.** `type: "packages"` backups rsync it
  as the `ethos-nas` service user. EthOS owns the folder, so its own files are always readable — but
  a container that runs as **root** writes root-owned files, and a folder it creates with `0700` on
  the host becomes unreadable (Home Assistant's `config/.storage` is the real case: root-owned 0700,
  `rsync` exits 23, the package backup fails). Rules for a manifest that declares `data`:
  run the service as the EthOS identity (`user: "${ETHOS_SERVICE_UID}:${ETHOS_SERVICE_GID}"` or a
  `PUID`/`PGID`/`USER_UID`/`USER_GID` env) when the image honours it, declare `data.uid`/`gid` for a
  fixed non-root uid, or document that the operator must grant access to the existing installs:
  `setfacl -m u:ethos-nas:rX <data folder>` (the mask is what blocks it — `getfacl` shows
  `user:ethos-nas:rwx #effective:---`). `ethos-pack lint` warns about a data folder with no
  `user:`/`PUID` and no `data.uid` (`homeassistant`, `jellyfin`, `plex` today), and a package that
  cannot be read is now skipped instead of failing the whole packages run (`docs/backup.md`).

## Changelog per version

Every published version must say what changed — the Package Center update card and the index
consumer render it (QTS-style release notes). Requirements:

- `manifest.json` carries a **`changelog`** field: a non-empty string, or a list of strings that
  `ethos-pack build` joins with newlines into one entry per version.
- The changelog must contain an entry **keyed by the current semver** — the entry starts with
  `<version>:` (for example `"1.4.0: atomic .cf writes (#219)"`). Older versions may follow in the
  same string, newest first; one line per change is the house style.
- `ethos-pack build` copies the changelog into the `index.json` entry as a plain string, so the
  signed index always exposes it without fetching each manifest.
- `ethos-pack lint` **fails** a package whose changelog is missing/empty or has no entry for the
  version in the manifest — bumping `version` without a changelog entry does not pass the gate.

```json
{
  "version": "1.4.0",
  "changelog": "1.4.0: atomic .cf writes (#219)\n1.3.7: TLS wizard fixes"
}
```

## Runtimes: compose, venv and files

A package declares one runtime; it is inferred when omitted (compose file → `compose`, otherwise
`files`). `compose` is the classic behaviour. `venv` exists so that dependency-heavy apps
(Music's yt-dlp engine, face-aware thumbnails with OpenCV, …) can leave the core `requirements.txt`
and install their own Python stack only when the package is installed. `files` is a bundle with no
service: a native UI that calls the core API (Photos, Music, Videos, Cameras, Kanban's
sibling apps) or plain assets. A `files` package reports status `ready` and Packages hides the
start/stop buttons. Background and the core/package boundary: `docs/app-store.md`.

```json
{
  "runtime": "venv",
  "files": [
    {"url": "https://…/server/main.py", "sha256": "64 hex", "path": "server/main.py"},
    {"url": "https://…/frontend/app.js", "sha256": "64 hex", "path": "frontend/app.js"}
  ],
  "ui": {"mode": "native", "entry": "frontend/app.js"},
  "healthcheck": {"scheme": "http", "port": 8096, "path": "/health"},
  "python": {
    "entry": "server/main.py",
    "port": 8096,
    "requires_python": "3.14",
    "requirements": ["yt-dlp==2026.10.26"],
    "wheels": [
      {"url": "https://files.pythonhosted.org/…/yt_dlp-2026.10.26-py3-none-any.whl",
       "sha256": "64 hex", "arch": "any", "filename": "yt_dlp-2026.10.26-py3-none-any.whl"}
    ]
  }
}
```

An **engine package** (a service the core calls but that has no window) omits `ui` entirely —
it then gets no desktop icon. `ethos-music-engine` and `ethos-media-enhance` are engines.

Rules enforced by `package_schema.validate_manifest`:

- `runtime: "venv"` requires `python` with a `port` (the loopback service port); it may not
  declare `compose`. A `python` block on a compose package is rejected. `ui` is optional.
  A busy `python.port` is re-mapped at install/update/start like a compose port (#375):
  the service launches on a free port nearby and the record carries the effective
  `python.port` + `port_remap`.
- `python.entry` must be listed in `files[]` (same rule as a native UI entry).
- `python.requirements` are plain `name` / `name<op>version` strings: no URLs, no `@`, no
  whitespace, no pip options, at most 100 entries. `requires_python` (e.g. `3.14`) is enforced
  before the venv is built.
- `python.wheels` must be non-empty, hash-pinned, and carry `arch` `x86_64`, `aarch64` or `any`.
  `any` is accepted only for a `-none-any.whl`. Sdists and bare filenames are rejected.
  `url` may point at an upstream file (PyPI CDN); the signed manifest's `sha256` is the
  integrity guarantee, so wheels do not have to be copied into this repository. When a dependency
  only publishes an sdist (for example `http_ece`), build a wheel and commit it under the package's
  `wheels/` directory, then point the entry at
  `https://raw.githubusercontent.com/…/<pkg>/wheels/<file>.whl`. `scripts/ethos-wheels` supports
  `--find-links <dir>` plus `--local-url-base <base>` for exactly this case (Sticky Notes uses it).
- `python.memory_mb` is optional: an integer 128–32768 (MiB) capping the service's address
  space. Absent means no cap — see “Memory caps for package services” below.
- `min_ethos_version` is enforced at install time (409 when the core is older).
- `requires` is installed first (depth-first, cycle-checked); `conflicts` blocks the install when
the named package is already present, and uninstalling a package that others require is refused.

Install/update/uninstall semantics:

1. Job steps for a venv package are `verify → download → policy → wheels → deps → deploy →
   venv → start → done` (update inserts `backup` before `venv`).
2. `package_wheels.stage` downloads every wheel for this machine's architecture into
   `<pkg>/.wheelhouse/` and verifies its sha256.
3. `package_runtime.build` creates `<pkg>/venv` and runs pip with
   `--no-index --find-links=<pkg>/.wheelhouse --only-binary :all:`; `PIP_CONFIG_FILE` is
   `os.devnull` and no index is reachable. The venv is always built in its **final** path — pip
   writes absolute paths that would break after the staging move.
4. `package_runtime.start` launches `<venv>/bin/python <python.entry>` as the service user with
   `ETHOS_PACKAGE_ID`, `ETHOS_PACKAGE_PORT`, `ETHOS_PACKAGE_DIR` and
   `ETHOS_PACKAGE_DATA_DIR` (`<DATA_DIR>/packages/data/<id>`). When `python.memory_mb` is set the
   launch rides the `services/child_limits.py` RLIMIT_AS launcher (same mechanism as the media
   children; see “Memory caps” below). stdout/stderr stream into the
   unified log store as `pkg:<id>`; the supervisor restarts a crashed service at most 3 times in
   10 minutes, then raises one `error` notification. The core reaches it through
   `services/package_client.py` (loopback only, `python.port`).
5. Status/start/stop/restart go through `GET /api/packages/{id}/status` and
   `POST /api/packages/{id}/action` exactly like compose packages; installed services are
   restarted on boot by `package_runtime.autostart_all()`.

### Memory caps for package services (audit A1)

Policy decided in ethos-nas#292 (audit finding A1: a runaway package service could pressure the
host's RAM; the core unit itself is hardened since v2.57.62 / #37):

- **Opt-in per package.** A venv package may declare `python.memory_mb` (integer, 128–32768 MiB).
  No field → no cap. There is deliberately **no global default**: the audit measured no need yet,
  and a blanket address-space cap could break VA-heavy services (ML stacks reserve far more virtual
  address space than resident memory). Packages adopt the cap when their footprint is known;
  a reasonable starting point for light HTTP services is 512 MiB.
- **Mechanism.** `package_runtime._service_command` wraps the launch with the existing
  `services/child_limits.py` launcher: `RLIMIT_AS = memory_mb` applied in the child before `exec`
  (no root, no per-package systemd unit — venv services are supervised children of the core, not
  systemd units; compose packages keep Docker's own `mem_limit` semantics).
- **OOM behaviour.** Exceeding the cap makes the service fail allocations (`MemoryError` /
  non-zero exit) instead of being picked as the kernel's OOM victim. The supervisor then applies
  its normal bounded restart (3× in 10 min) and, if the service keeps dying, raises one `error`
  notification — a leaking package degrades to “not running”, never to host-wide memory pressure.
- **Guard.** `tests/test_package_runtime.py` covers schema accept/reject, launcher wiring and a
  real capped service start.

## Capabilities

`capabilities` is a list of manifest strings, defaulting to `["compose"]`. Unknown values are
rejected at manifest validation, so a typo cannot silently disable a policy gate. The index entry
carries the same list (`ethos-pack build` copies it) and Packages shows a badge for it.

| Capability | Unlocks |
|---|---|
| `compose` | implied by shipping a compose file; nothing extra |
| `kvm` | the **only** `devices:` exception: `/dev/kvm` (optionally `"/dev/kvm:/dev/kvm:rwm"`) |
| `dri` | `/dev/dri` and `/dev/dri/renderD*` devices (Intel/AMD VAAPI/QuickSync) — passed through only when the host has an openable render node |
| `nvidia` | `/dev/nvidia*` devices plus `runtime: nvidia`, `gpus:` and GPU `deploy…devices[]` reservations — only when the driver **and** the Docker nvidia runtime are present |
| `net_admin` | `cap_add: ["NET_ADMIN"]` and the forwarding sysctls `net.ipv4.ip_forward`, `net.ipv4.conf.all.src_valid_mark`, `net.ipv6.conf.all.forwarding` (values `"0"`/`"1"`). `NET_ADMIN` is granted inside the container's own network namespace; `network_mode: host`, `privileged` and host devices stay rejected, so the package cannot change host interfaces, routes or firewall rules. Used by `ethos-vpn` |

### The `net_admin` exception (VPN endpoints)

A WireGuard endpoint has to create its own `wg` interface and its own NAT rules, which needs
`NET_ADMIN`. It is the narrowest exception that makes that possible:

- only the id `NET_ADMIN` is accepted; `NET_RAW`, `SYS_ADMIN`, `ALL` and every other capability are
  rejected, with or without the manifest capability;
- the sysctl allowlist is fixed (three namespaced forwarding keys, `"0"`/`"1"` only) — `kernel.*`
  and friends stay rejected;
- the container keeps bridge networking, published ports only (the VPN publishes UDP 51820),
  no host PID/IPC, no devices, no docker socket — everything else in this document still applies.

Spec for the package that uses it: `docs/vpn.md`.

### Hardware transcoding (GPUs)

A media server cannot ship a GPU: the *host* has one or it does not. A package therefore declares
the capability and EthOS materialises the devices at install/start time
(`services/gpu_host.py` probes, `services/package_gpu.py` builds the fragment):

```json
{
  "capabilities": ["compose", "dri", "nvidia"],
  "system_requires": ["docker"]
}
```

```yaml
# what EthOS writes into the package's docker-compose.override.yml — never into
# the signed compose file, because a GPU-less NAS must still be able to install
services:
  jellyfin:
    devices: ["/dev/dri/renderD128"]
    group_add: ["990", "44"]          # render/video gids read from the host
```

Rules:

- The **manifest only names capabilities**; the device list, the group ids and `runtime: nvidia` are
  computed from the probe, so a package cannot request an arbitrary host device. The signed compose
  file may also declare `/dev/dri` itself — the policy accepts it only with the `dri` capability — but
  then the install fails on a NAS without a GPU, which is why the override is the recommended path.
- **No hardware, no failure.** Without an openable render node (or without the NVIDIA runtime) the
  fragment is empty, no override is written, the package installs and transcodes on the CPU. The
  detail dialog and `GET /api/packages/catalog/{id}` (`gpu_status`) explain which case applies, and
  the job log records it (`GPU requested (dri) but unavailable — software transcoding only`).
- **NVIDIA is probe-only.** EthOS never installs a driver or the container toolkit; the catalog
  shows the exact commands (`nvidia-container-toolkit`, `nvidia-ctk runtime configure`, restart
  Docker). A driver without that runtime reports *unavailable* instead of starting a container that
  cannot see the GPU.
- **Re-probe without reinstalling.** The override is regenerated on install, update,
  `POST /api/packages/{id}/repair-ports` (Packages: “Repair ports & devices”) and on
  start/restart, so installing a driver or joining the `render` group is a Stop → Start.
- The probe is also published as `gpu` in `GET /api/system/status` (`dri.available`, `dri.nodes`,
  `dri.openable`, `dri.render_gid`, `dri.video_gid`, `dri.vendor`, `nvidia.available`, …).
- Compose interpolation gets `ETHOS_RENDER_GID`, `ETHOS_VIDEO_GID`, `ETHOS_GPU_VAAPI` (`1`/`0`) and
  `ETHOS_GPU_NVIDIA` (`1`/`0`) next to `ETHOS_SERVICE_UID/GID` and `ETHOS_PACKAGE_DATA_DIR`.
- Jellyfin and Plex are the reference packages (`docs/media-server-packages.md`).

Without the capability the install fails with “device /dev/dri requires capabilities: [\"dri\"] in the
manifest”, and `runtime: nvidia`/GPU `deploy` blocks are rejected the same way. The `/dev/dri`
render node itself is the VRAM probe: the host may expose it but the account running the container
must be able to open it (root:render 0660 → `usermod -aG render,video ethos-nas`).

`compose_policy.lint_compose(text, capabilities)` keeps rejecting every other device. Without the
capability the install fails with “device /dev/kvm requires capabilities: ["kvm"] in the manifest”.
`/dev/kvm` is itself a capability probe: `GET /api/system/status` reports
`virtualization: {"kvm": true|false, "device": "/dev/kvm"}`, and a package must degrade gracefully
(for example QEMU `-accel tcg`) when the host has none.

## System requirements

`system_requires` declares **host software** a package cannot ship itself. Allowed values are the
registry ids in `backend/services/system_deps.py`; anything else is rejected at manifest validation.
Which host tools belong to the core baseline (`setup_scripts/install.sh`) versus a package's
`system_requires` — and why (USB/NTFS vs Samba/NFS) — is decided in
[`docs/app-store.md` → Storage/USB and Shares: core vs package](app-store.md#storageusb-and-shares-core-vs-package).

| id | Binaries probed | apt package | Lifecycle |
|---|---|---|---|
| `docker` | `docker` | `docker.io` | Installed on demand through `ethos-docker-install`; **never** auto-removed (shared by every compose package) |
| `samba` | `smbd`, `testparm`, `smbpasswd` | `samba` | Installed with the package through `ethos-system-deps`; removed again when the last package that needs it goes away |
| `archive-tools` | `bsdtar`, `7z` | `libarchive-tools 7zip` | **Optional**: installs `bsdtar` (`.7z`, `.rar`, `.zst`, `.lz4`) and 7-Zip (split volumes, encrypted archives) for File Manager and Download Manager extraction; a missing tool never fails an install/update, and the ownership is released like Samba's |
| `nfs-kernel-server` | `exportfs`, `rpc.nfsd` | `nfs-kernel-server` | Offered by the NFS Exports card in the `ethos-shares` package (Package Center → Shares → NFS) when the server tooling is missing; installed through `ethos-system-deps` on admin confirmation, then `exportfs -r` re-applies `/etc/exports`. **Never** auto-removed (shared infrastructure, like Docker) |
| `rclone` | `rclone` | `rclone` | **Optional** offsite replication for `backup-manager`: installed automatically with/updated alongside the package through `ethos-system-deps` when the helper is available; a missing binary never blocks local backups, and the ownership is released when no installed package needs it |

```json
{ "system_requires": ["samba"] }
```

A manifest that ships a compose file **automatically declares `"docker"`** — `validate_manifest`
and `ethos-pack build` both normalize it into `system_requires`, so Package Center can offer the
engine install (or show the missing binary) before the first `compose up` instead of failing inside
the `start` step.

**Host software follows the package.** Two root-owned helpers do the privileged work; neither takes
an arbitrary package name:

| Helper | Interface | sudoers |
|---|---|---|
| `/usr/local/bin/ethos-docker-install` | argument-free | one rule |
| `/usr/local/bin/ethos-system-deps` | `<install\|remove> <id>` | one exact rule per (action, id) |

- `ensure()` (install/update, `deps` step) probes first. A satisfied requirement does nothing; a
  missing serviceable one is installed through the helper and recorded in
  `<DATA_DIR>/packages/system_deps.json` as **EthOS-owned** with the package that pulled it in.
- `release()` (uninstall, `sysdeps` step) removes an EthOS-owned requirement only when **no other
  installed package declares it** and the registry marks it `autoremove`. Software the operator
  installed by hand is never touched — it is not in the ownership store.
- Registry flags per id: `serviceable` (EthOS may install/remove), `autoremove` (may be removed on
  uninstall), `provisionable` (dedicated helper — Docker), `optional` (recommended extra — a missing
  tool is logged instead of failing the install; the helper is still used when it is available).
- Optional example: `download-manager` declares `system_requires: ["archive-tools"]`. Without the
  helper/sudoers rule the package still installs, File Manager simply keeps reporting that no
  extractor is installed until the operator installs `libarchive-tools` and `7zip`.
- Probe uses absolute candidates (`/usr/sbin`, `/usr/bin`, …) before `shutil.which`, because the
  service account's `PATH` usually lacks `/usr/sbin`.
- Without the helper (host installed before this feature), the job fails with HTTP 503 telling the
  operator to re-run `sudo bash setup_scripts/setup_service.sh` or to run the `apt` command shown.
- `GET /api/packages/catalog/{id}` returns `system_status`: `[{id, label, ok, missing_tools, hint,
  provisionable, serviceable, autoremove, owned}]`, so Packages warns **before** the click. The
  detail dialog shows a red “Cannot install yet” box with the command and disables Install/Update
  only for requirements EthOS cannot provision.
- Cards show one badge per requirement; Samba Shares is the reference package. Core features that
  need the same tool reuse the probe (`shares_service.require_samba()`), so the app and the catalog
  can never disagree.

### Known failure mode — missing sudoers rule after an update (#377)

`deploy/ethos-update` re-applies privileged configuration **only** from `deploy/provision.json`
(via `/usr/local/bin/ethos-provision`, file `/etc/sudoers.d/ethos-nas-provided`). The installer's
consolidated `/etc/sudoers.d/ethos-nas` is written only by `setup_scripts/setup_service.sh`. If a new
`system_requires` id is added to `SYSTEM_DEPS_IDS` but **not** to the `sudoers` list in
`provision.json`, hosts updated through the normal update path never get its NOPASSWD rule: the
helper call dies with `sudo: a password is required` and the NFS card in the `ethos-shares` package used to show
only a generic “Failed to install the NFS server”. This happened with `nfs-kernel-server` (#357 →
#377); `tests/test_provision_helper.py` now fails when an installer id has no matching
install+remove rule in `provision.json`.

**Recovery on an affected host:** run `sudo bash setup_scripts/setup_service.sh` once (or apply any
core update — provisioning re-applies the signed manifest automatically). The API now answers with
the actionable cause (`… NOPASSWD rule … is missing or stale …`) instead of a bare failure.

## Official source on fresh installs

If no sources are configured, startup seeds one **pinned** source so a new EthOS install can browse
the public catalog without copying a key:

| Setting | Default |
|---|---|
| `ETHOS_PACKAGES_DEFAULT_SOURCE` | `true` |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_NAME` | `EthOS Community Packages` |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_URL` | `https://raw.githubusercontent.com/SyncHot/ethos-packages/main/index.json` |
| `ETHOS_PACKAGES_DEFAULT_SOURCE_KEY` | the publisher's base64 Ed25519 public key |

The key is a **trust anchor from EthOS configuration**, never downloaded from the repository —
otherwise a compromised repository could replace both the index and its key. Existing installs with
any source are left untouched; edit that source (Sources → Edit → Signed + key) instead. Tests set
`ETHOS_PACKAGES_DEFAULT_SOURCE=0` so they never depend on GitHub.

## Signing and publishing

```bash
# 1. create a repo key (private key stays out of git)
./scripts/ethos-pack keygen --out-dir ~/.ethos-pack-keys

# 2. build manifests/index with absolute URLs and hashes
./scripts/ethos-pack build \
  --repo ~/apps/compose/ethos-nas-packages \
  --base-url https://raw.githubusercontent.com/SyncHot/ethos-nas-packages/main

# 3. sign the raw index bytes
./scripts/ethos-pack sign \
  --repo ~/apps/compose/ethos-nas-packages \
  --key ~/.ethos-pack-keys/repo.key

# 4. verify locally (and in CI)
./scripts/ethos-pack verify \
  --repo ~/apps/compose/ethos-nas-packages \
  --pub ~/.ethos-pack-keys/repo.pub
```

`build` accepts a package manifest whose `compose`/`files` entries are local paths; it rewrites them
to URLs with sha256 hashes and writes `manifest_sha256` into the index. Commit `index.json`, the
manifests and `index.json.sig`; never commit `repo.key`.

## Key rotation and revocation

If the repository signing key leaks — or the signer rotates out — rotate it; a leaked key has no
trust path left:

```bash
# 1. generate a new key, re-sign index.json and refresh the repo's public half
./scripts/ethos-pack rotate \
  --repo ~/apps/compose/ethos-packages \
  --key-dir ~/.ethos-pack-keys-2026   # a fresh directory; never reuse a leaked key file

# 2. verify locally with the new public half (and in CI)
./scripts/ethos-pack verify \
  --repo ~/apps/compose/ethos-packages \
  --pub ~/.ethos-pack-keys-2026/repo.pub
```

`rotate` writes a new `repo.key` (0600, stays on the offline signing machine) + `repo.pub`,
re-signs the raw `index.json` bytes into `index.json.sig`, refreshes `<repo>/repo.pub` and prints
the new public key (base64) with its `key_id` fingerprint — the same value EthOS shows for a
pinned source.

**Distribute the new public half** (the key is a trust anchor from configuration, never
downloaded from the repository):

1. Commit `index.json.sig` + `repo.pub` in the packages repository and push.
2. Existing installs: **Sources → Edit** on the pinned source and paste the new public key.
   EthOS evicts that source's cached index, so the next browse re-verifies against the new key
   immediately — no waiting out the 15-minute TTL.
3. Fresh installs: update `ETHOS_PACKAGES_DEFAULT_SOURCE_KEY` in the EthOS configuration.

**Revocation semantics.** A pinned source trusts exactly one key at a time; replacing it revokes
the old one. Signatures from the old key fail verification (`Repository signature is invalid`,
HTTP 502), and because the cached index is evicted on any key/trust change, a revoked key cannot
keep serving data through the cache or the stale-cache fallback. There is no separate revocation
list — the pinned key *is* the allowlist.

**Installed packages are unaffected.** Rotation only changes which key verifies the catalog
index; installed records keep their own `manifest_sha256` chain and keep working, and the next
update verifies against the index signed with the new key. Never commit or distribute `repo.key`.

## Install layout and state

| Path | Content |
|---|---|
| `<DATA_DIR>/packages/installed.json` | versioned installed records |
| `<DATA_DIR>/packages/sources.json` | source config: url/name/public_key/key_id/trust/enabled |
| `<DATA_DIR>/packages/cache.json` | per-source index cache (TTL 15 min) |
| `<DATA_DIR>/packages/apps/<id>/` | deployed compose + files + `ethos-package.json` |
| `<DATA_DIR>/packages/.staging/` | verified downloads before the swap |
| `<DATA_DIR>/packages/.backup/` | previous version during an update |

Startup migration (`packages_store.migrate_legacy`) converts the old bare-list stores and moves
`<DATA_DIR>/<id>` to `packages/apps/<id>`. Package state is included in config export/import.

## Backing up packages

`Backup Manager` has a schedule type for installed packages (`docs/backup.md` → "Packages"). It
snapshots `packages/apps/<id>` (compose file, generated override, `files[]` payload, manifest copy),
the record's `data_dir` (also when an admin root such as `/mnt/SharedDrive/ethos-packages/<id>` is in
use), the compose project's named volumes, the images and the package record — and restores them in
place: a missing record is registered again and the service started, so a rebuilt NAS gets its
packages back. `settings_values` (passwords, claim tokens) are part of the snapshot, so the
destination must be a folder you control.

## Uninstall semantics

`DELETE /api/packages/{id}` always stops and removes the containers, the compose network and the
package directory. Two opt-in flags extend it; both default to **off** so a reinstall resumes with the
package's state (scan logs, certificates, settings):

| Flag | Effect |
|---|---|
| `remove_volumes=1` | `docker compose down --volumes` — deletes the named volumes declared by *this* package's compose file |
| `remove_images=1` | `docker rmi` for the images the compose file references, but only while no container uses them |
| `remove_data=1` | deletes `<DATA_DIR>/packages/data/<id>` — the state every runtime keeps across a reinstall (job step `data`) — **and** the core state a UI-only package owns |

A UI-only package keeps its configuration in the core instead of the package data root:
`ethos-surveillance` is only the Cameras window, while `camera_service` / `camera_runner` and the
stores (`surveillance.json`, `surveillance_settings.json`, `surveillance_events.json`,
`surveillance_exports.json`, `surveillance/{snaps,events,clips,exports,live}`) live in EthOS. That
state is allowlisted in `services/package_state.py` — never read from a manifest or a request — and
`remove_data=1` deletes it after stopping the pipelines. Recordings are **kept** (they may sit on an
external volume); without the purge the engine kept restarting ffmpeg for a package that was gone.

`GET /api/packages/{id}/uninstall-preview` includes
`data: {path, paths[], exists, size_bytes, has_package_data, core?, label?}`, and the uninstall dialog
offers a third checkbox with that size (pre-ticked when the package has no data root of its own, so
the state would otherwise be unreachable). A package that was already removed leaves its data
directory behind by design; `GET /api/packages/orphans` lists those directories (with total size) and
the leftover core state (`core: true`, with `label`), and `DELETE /api/packages/orphans/{id}` purges
both — Packages shows them under **Installed → Unused package data**.

Removal is deliberately scoped: there is no `docker image prune` / `docker volume prune` anywhere in
the flow, because those act on the whole host and would delete unrelated stacks. Images still used by
another container are reported in `shared_images[].in_use_by` (container + compose project) and kept;
the UI greys them out with the owning package name.

`GET /api/packages/{id}/uninstall-preview` returns
`{containers, volumes, images[], shared_images[], has_compose, docker}` so the confirmation dialog can
show exactly what would go. It is read-only and degrades to empty lists with `docker: false` when the
Docker CLI is unavailable.

Job steps for an uninstall are `stop → images (only when requested) → cleanup → data → done`; image
results and skipped shared images are written to the job log.

## Compose policy

Rejected before deploy: `privileged`, `network_mode/pid/ipc: host`, `cap_add`, `security_opt`,
`volumes_from`, `build`, `extends`, `include`, `docker.sock`, and `env_file` paths
outside the package directory. Host binds are limited to `/home`, `/mnt`, `/media` and the
package's **own** package/data root; every other path inside the package store (another
package, `installed.json`, `sources.json`) is rejected even when `DATA_DIR` itself lives under
`/home`. Unpinned images (`:latest` or no tag/digest) produce a warning.

`devices`, `runtime:`, `gpus:` and `deploy:` are capability-gated instead of banned outright:

| Key | Allowed with | Notes |
|---|---|---|
| `devices: [/dev/kvm…]` | `kvm` | hardware VMs |
| `devices: [/dev/dri…]` | `dri` | Intel/AMD VAAPI/QuickSync |
| `devices: [/dev/nvidia…]` | `nvidia` | NVENC |
| `runtime: nvidia` | `nvidia` | only `runc`/`nvidia` are accepted values |
| `gpus: all \| device=…` | `nvidia` | |
| `deploy.resources.reservations.devices[]` | `nvidia` | driver must be `nvidia`, capabilities ⊆ `gpu/video/compute/utility`; every other `deploy` key is rejected |

Anything else under `devices`, an unknown `runtime` (kata, sysbox, …) or a foreign driver is
rejected with a message naming the missing capability. The generated
`docker-compose.override.yml` (port remap + GPU passthrough) is written by EthOS from the host
probe, never from manifest input.

## API

| Method | Path | Notes |
|---|---|---|
| GET | `/api/packages` | installed records (`packages` + `items`) |
| GET | `/api/packages/desktop-icons` | public icon list |
| GET/POST/PATCH/DELETE | `/api/packages/registry/sources…` | source CRUD (mutations admin) |
| GET | `/api/packages/registry/browse` | merged catalog (`q`, `category`, `channel`) |
| POST | `/api/packages/registry/refresh` | force re-fetch |
| GET | `/api/packages/catalog/{id}` | entry + verified manifest |
| GET | `/api/packages/updates` | packages with an update |
| POST | `/api/packages/install` | `{package_id, source?}` → `{job_id}` |
| GET | `/api/packages/jobs[/{id}]` | job status, steps and log |
| POST | `/api/packages/{id}/update` | `{job_id}` |
| DELETE | `/api/packages/{id}` | `{job_id}`; `?remove_volumes=1&remove_images=1&remove_data=1` |
| GET/DELETE | `/api/packages/orphans[/{id}]` | admin: data directories left behind by uninstalled packages |
| POST | `/api/packages/{id}/action` | start/stop/restart |
| GET | `/api/packages/{id}/status` | compose status |
| GET | `/api/packages/{id}/uninstall-preview` | admin: volumes, images and containers an uninstall can remove |
| GET | `/api/packages/{id}/ui/{path}` | authenticated native UI asset (declared files only) |
| GET/POST/PUT/PATCH/DELETE | `/api/packages/{id}/proxy/{path}` | authenticated proxy to the package `ui.port` (loopback); admin-only unless `user_access` |

**Streaming.** A request that carries `Accept: text/event-stream` is relayed to the package service
without buffering (`backend/routers/packages.py::_stream_package`): the proxy copies every chunk the
package writes straight into the client response and adds `X-Accel-Buffering: no`, so a token, a log
line or a progress frame reaches the browser while the package is still working. Every other request
keeps the buffered contract (`read()` + one `Response`), which is what a plain GET wants. Package
services should answer such requests with `Content-Type: text/event-stream` and flush each frame;
`tests/test_package_proxy_stream.py` pins both halves of the contract.

Job payloads carry `progress` (0–100), `step_index`/`step_total` and the `steps[]` history so clients
can render a determinate bar. Each step owns a slice of the bar (`verify` 0–17 %, `download` 17–33 %,
…) and the `download` slice is interpolated per verified file. Package downloads and manifest fetches
run via `asyncio.to_thread`, so `POST /install` returns the job id immediately and progress polls stay
responsive. The Packages UI shows a live bar with the step label and last log line, disables
conflicting actions while a job runs, and re-attaches to a queued/running job when the window reopens.
**Update all** (toolbar, admin-only, visible only while updates are pending) walks the pending list
sequentially through `POST /api/packages/{id}/update`, so a failing update cannot block the rest —
each package keeps its own rollback and the button reports `n/m` progress.

## Legacy compatibility

- v1 packages without scripts still install from an **unverified** source (no manifest hash/signature).
- v1 packages with non-null scripts are rejected; port them to `files[]` + compose.
- The old `registry_sources.json`/`registry_cache.json` are migrated on first start.

## Limits

`ETHOS_PACKAGES_MAX_INDEX_BYTES` (5 MB), `ETHOS_PACKAGES_MAX_MANIFEST_BYTES` (2 MB),
`ETHOS_PACKAGES_MAX_ARTIFACT_BYTES` (256 MB), `ETHOS_PACKAGES_TTL_SECONDS` (900),
`ETHOS_PACKAGES_MIN_FREE_MB` (2048 — install/update answer 507 below it),
`ETHOS_PACKAGES_DOCKER_ROOT` (auto-detected), `ETHOS_PACKAGES_UPDATE_CHECK` (true) /
`ETHOS_PACKAGES_UPDATE_CHECK_HOURS` (6), `ETHOS_PACKAGES_HEALTH_CHECK` (true) /
`ETHOS_PACKAGES_HEALTH_INTERVAL_SECONDS` (90).

## Automatic update check

`GET /api/packages/updates` is passive. `services/package_update_service.py` runs in the lifespan
and refreshes the (cached) catalog every `ETHOS_PACKAGES_UPDATE_CHECK_HOURS`, sleeping first so a
short-lived dev instance never reaches the network. Each installed package with a newer version
produces one Notification Center event (`dedupe_key=pkg-update:<id>:<version>`, action opens
Packages); a package that is updated or uninstalled simply stops being reported. Repository
failures are logged and never break startup or shutdown.

## Container health

`GET /api/packages/{id}/status` answers `{status, runtime, health, containers}` for compose packages;
`health` aggregates `docker compose ps --format json` (`unhealthy` beats `starting` beats `healthy`,
otherwise `none`) and `containers[]` carries `{name, service, state, health, exit_code}`. The
Packages table shows the aggregate next to the project status, so a restart loop no longer looks
“running”.

`services/package_health_service.py` samples every installed compose package every
`ETHOS_PACKAGES_HEALTH_INTERVAL_SECONDS` (90 s; disable with `ETHOS_PACKAGES_HEALTH_CHECK=false`)
and publishes one `warning` when a container turns `unhealthy` or enters `restarting`
(`dedupe_key=pkg-health:<id>/<container>`) and one `info` when it recovers. Observed state lives in
`<DATA_DIR>/packages/health.json` (versioned `json_store`), so a core restart does not re-alert a
condition the operator already saw.

## Docker access and the NAS account

`package_installer._compose_env()` exports `ETHOS_SERVICE_UID`, `ETHOS_SERVICE_GID` and
`ETHOS_DATA_DIR` to every `docker compose` call, so a manifest can run its container with the same
identity as EthOS (`PUID: "${ETHOS_SERVICE_UID:-1000}"`). Without it, a container that writes to
`/mnt` or `/media` creates files the NAS and its users cannot edit; `compose_policy.lint_compose`
warns when a read-write share bind has neither `PUID`/`PGID` nor `user:`.

The install/update preflight checks the free-space reserve on **both** `DATA_DIR` and Docker's root
(`ETHOS_PACKAGES_DOCKER_ROOT`, auto-detected with `docker info`): images do not live in the package
store, so a full `/` must fail the check too.

## Repository hygiene (`ethos-pack`)

`ethos-pack lint --repo DIR` fails on a name that equals the id, a missing `min_ethos_version`, an
unpinned image (`:latest`, `:stable`, a tag without a version), a compose service without a
`restart:` policy, an invalid `ui.expose`/`ui.auth` pair, a non-HTTPS screenshot, an index that
lags its manifest, and a README catalog table that is missing or on an older version.
`ethos-pack readme --repo DIR` regenerates that table between `<!-- catalog:start -->` and
`<!-- catalog:end -->` from `index.json`, and `build` recomputes the compose hash from the local
file so editing compose cannot leave a stale hash in the signed index. The packages repository's
CI runs the same checks in `.github/scripts/validate_repo.py`.
`ETHOS_PACKAGES_ALLOW_PRIVATE` enables LAN repos; `ETHOS_PACKAGES_ALLOW_INSECURE` is test-only.

## Status

- [x] Schema v2, reserved ids, scripts rejection
- [x] Ed25519 index signatures + sha256 chain
- [x] Key rotation (`ethos-pack rotate`) with cache eviction and old-key revocation semantics
- [x] Versioned stores + startup migration
- [x] Compose policy
- [x] Jobs (install/update/uninstall) with rollback
- [x] Catalog/detail/sources/updates UI
- [x] Install/uninstall progress bar with step, percentage and log line
- [x] "Update all" — sequential updates with per-package rollback
- [x] Native UI modules + authenticated loopback proxy
- [x] Optional volume/image removal on uninstall
- [x] Unit, CLI, signed-repo and API tests
- [x] `system_requires` (Docker Engine) resolved at install time
- [x] `system_requires` registry: host binaries probed before deploy, installed with the package
      through a root-owned helper (one sudoers rule per (action, id)), and removed on uninstall when
      no installed package needs them any more (ownership store + refcount, never touches software
      the operator installed by hand)
- [x] `runtime: "venv"` — offline wheelhouse, private per-package venv, supervised loopback process
- [x] `min_ethos_version` enforced for new installs
- [x] Compose packages declare Docker implicitly; install/update preflight free disk space (507)
- [x] Background update check publishes one Notification Center event per package version
- [x] App-data preview, opt-in purge (`remove_data=1`) and orphan-data cleanup
- [x] Window UIs declare `ui.expose`/`ui.auth`; loopback and mixed-content frames fall back to a tab
- [x] `ui.embed: false` for apps that refuse framing (Jellyfin, Plex)
- [x] GPU capabilities `dri`/`nvidia`: host probe, `gpu_status`, override passthrough, CPU fallback
- [x] `ethos-pack lint` / `readme` + CI drift guards (pins, restart policies, README table)
- [x] Container health in `/status`, aggregate badge and unhealthy/recovery notifications
- [x] `ETHOS_SERVICE_UID/GID` exported to compose; policy warns about share writes without PUID
- [x] Free-space reserve checked on `DATA_DIR` **and** Docker's root
- [x] Stable/Beta channel filter in Package Center
- [x] Package Center "New & recently updated" carousel on Available tab (sorted by `updated_at`/`added_at`, badges New/Updated ≤14 days, hidden when no metadata or filters active)
- [x] Explicit consent before installing a LAN port that has no login
- [x] Dependency resolver: `requires` installed first, `conflicts` and dependent-uninstall blocked
- [x] Core extraction: `ethos-music-engine` (yt-dlp) and `ethos-media-enhance` (OpenCV) published
- [ ] Sign and publish `ethos-nas-packages` (needs the private key)
- [ ] Port `vm-manager` to declarative `files[]` and publish

## i18n (catalog metadata + native UI catalogs, en/pl)

English `name` / `description` stay canonical; translations are additive in the manifest:

```json
"i18n": {
  "default": "en",
  "metadata": { "pl": { "name": "Zdjęcia", "description": "Przeglądaj zdjęcia" } },
  "catalogs": { "en": "frontend/locales/en.json", "pl": "frontend/locales/pl.json" }
}
```

- `i18n.metadata[locale]` localizes Package Center cards/details (`localizePackageField()`);
  the catalog `index.json` entry carries the same `i18n` block so cards render without fetching
  the manifest.
- Native packages (`ui.mode == "native"`) must declare `i18n.catalogs`; every catalog path must be in
  `files[]`, flat JSON `key -> string`, with parity across locales (keys + `{placeholder}` names).
  `scripts/ethos-pack build/lint` validates this; the authenticated asset endpoint serves the files.
- Native renderers get `ctx.t(key, params)`, `ctx.tp(key, count, params)`, `ctx.locale` and
  `ctx.locales` (see `docs/i18n.md`); `package-windows.js` and `package-ribbon.js` load catalogs over
  the existing `/ui/<path>` route. Missing catalogs log a warning and fall back to English.
- Packages without `i18n` still build/install and render English. The package guard
  (`tests/test_package_i18n.py` in `ethos-packages`) enforces native catalogs and keeps a shrinking
  legacy allowlist for existing packages.

## Deferred

- Key rotation / multiple keys per source.
- Hosted upload server and local repo UI.
- Container image builds on the NAS, and installing OS packages for a package (`apt` stays out of
  scope on purpose: `system_requires` only probes and reports; only Docker is provisionable).
- Wheel deduplication across packages (each venv keeps its own copy by design).
- systemd transient units instead of the in-process supervisor (packages would survive core restarts).
