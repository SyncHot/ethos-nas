# Terminal — spec

Browser PTY terminal: WebSocket → PTY → xterm.js. One process serves it; no
build step, no external terminal service.

- Backend: `backend/routers/terminal.py` (`WS /ws/terminal/{target}`,
  `GET /api/terminal/options`)
- Frontend: `frontend/static/apps/terminal.js` (tabs, status, target picker),
  `frontend/static/core/terminal-target.js` (default target), vendored
  `frontend/static/vendor/xterm/` (xterm 5.5.0 + addon-fit 0.10.0, precached by
  `frontend/sw.js`)
- Tests: `tests/test_terminal.py`

## Targets and authorization

**Every target is admin-only.** A shell on the host, as another user, inside a
container or in an agent CLI all bypass `path_scope` and file permissions, so a
non-admin JWT gets close code 4003. `GET /api/terminal/options` answers 403 for
non-admins, and the registry hides the app (`APP_MIN_ROLE.terminal = 'admin'`)
so no dead window appears.

| Target | Command |
|---|---|
| `host` | `/bin/bash --login` (the account running the server) |
| `login` | in-PTY login prompt: asks for the login name, then `su - <name>` asks for the password; retries on failure (used by the `/terminal` PWA for every new tab) |
| `sudo` | `sudo /bin/bash --login` (hidden when the service account has no sudo rule) |
| `user:<name>` | `su - <name>` — PAM password prompt inside the PTY |
| `container:<name>` | `docker exec -it <name> /bin/sh -c '…exec bash or sh…'` (bash fallback for alpine/busybox images) |
| `agent:<name>` | allowlisted agent CLI (`pi`, `opencode`, `claude`) with the login user's HOME + a service-owned XDG cache |

## Session persistence (tmux) and reconnect

The frontend generates a stable per-tab session id (`sid`, `crypto.randomUUID`
with an insecure-context fallback) and passes it as `?sid=`. The **first**
session after a page load reuses the sid stored in `sessionStorage`
(`ethos-terminal-sid`), so a browser reload re-attaches instead of orphaning
the old tmux session; additional tabs get fresh sids. When tmux is installed
and the sid matches `^[A-Za-z0-9_-]{8,64}$`, the target command runs inside
tmux session `et-<sid>` via `tmux new-session -A`:

- WebSocket drop / browser reload → `core/ws.js` reconnects with the same sid →
  **re-attaches to the same shell** (processes and scrollback survive);
- ethos-nas restart → sessions survive **when the dedicated terminal server is
  installed** (below); without it they die with the service;
- no tmux or invalid/missing sid → ephemeral direct PTY (the old behavior).

### The dedicated terminal server (`ethos-terminal.service`)

`ethos-nas.service` runs `KillMode=mixed`: a restart SIGKILLs every child, so a
tmux server spawned by the backend would die with all its sessions. The fix is
`deploy/ethos-terminal.service` (installed by `setup_scripts/setup_service.sh`,
which also installs tmux on machines that lack it): a small watchdog keeps one
`ethos-keepalive` session alive on a private socket,
`/run/ethos-terminal/tmux.sock` (`settings.TMUX_SOCKET`, env `ETHOS_TMUX_SOCKET`),
so the tmux server — and every `et-*` session on it — lives in *its own* cgroup
and outlives ethos-nas restarts and deploys. A tmux server exits when its last
session is gone (and `tmux start-server` does not keep an empty server alive),
which is why the watchdog maintains the keepalive session; the stale-session
reaper only ever kills `et-*`, never the keepalive.

The backend uses the dedicated socket whenever the socket file — or its
directory — exists, and falls back to tmux's default socket otherwise (the
pre-unit behavior). Stopping/restarting `ethos-terminal.service` on purpose ends
all persistent sessions (that is the intended admin action); an ethos-nas
restart does not.

**Existing machines:** core updates (`ethos-update`) do not add the unit — run
`sudo bash setup_scripts/setup_service.sh` once after upgrading to get
restart-surviving terminal sessions. New installs get it automatically
(`install.sh` installs tmux; `setup_service.sh` installs and starts the unit).

Stale `et-*` sessions **idle** for over 24 h are reaped (best-effort) on each
new connection — staleness is measured by `#{session_activity}` (last activity),
not creation time, so a session used yesterday survives when it detaches today;
attached sessions are never reaped. Reconnect UX: the tab keeps its scrollback
(no `term.reset()`), status shows `disconnected — retrying in Ns`, and tmux's
attach redraw restores the live screen.

## Wire protocol

- Binary frames → raw PTY input; text frames are control messages
  (`{"type":"resize","cols":N,"rows":M}`, `{"type":"ping"}` keepalive — both
  dropped, never typed into the PTY) or verbatim user input.
- PTY output is pumped with `loop.add_reader` + a buffered drain task — no
  blocked executor threads per session. **Backpressure:** reads pause above an
  8 MiB buffer and resume once the drain brings it under 2 MiB, so a stalled
  client cannot make the buffer grow without bound.
- PTY **input** (including big clipboard pastes) is buffered and written in
  2 KiB chunks on a non-blocking master fd with `add_writer` backpressure —
  the tty line discipline only holds ~4 KiB, so a single blocking write of a
  large paste would stall the event loop or drop data. Input beyond 8 MiB
  pending is dropped with a warning.
- Auth: the JWT is read from `?token=` or, as a fallback, from a browser session
  cookie (same pattern as `_get_token` in `backend/main.py`), so the token need
  not land in access logs.

## Limits and lifecycle

- 32 sessions global, **8 per user**, close 1013 when exceeded.
- Idle timeout: 4 h without client input → notice + close 4000 (tmux keeps the
  work; reconnect re-attaches).
- Shell exit (close 1000) **stops** the tab — it does not silently respawn. The
  status reads `shell exited — pick a target to reconnect`; the target picker
  reconnects the tab on demand.
- Session env is built from an allowlist (`PATH`, locale vars) plus
  HOME/USER/LOGNAME of the account the session runs as — **server secrets never
  leak into shells**.

## Clipboard image paste

- The frontend (desktop app **and** `/terminal` PWA) intercepts `paste`
  events that carry an image, uploads each file to
  `POST /api/terminal/paste-image` (admin-only, multipart: `target`, `sid`,
  `file`) and inserts the returned path(s) into the prompt via `term.paste()` —
  nothing is executed; the user presses Enter. Both frontends share
  `frontend/static/core/terminal-paste-image.js` (`attachImagePaste`,
  `pasteImageFiles`, `quoteShellPath`); the Code Editor package keeps its own
  copy of the contract because packages cannot import core modules.
- **The listener must be registered in the capture phase**
  (`addEventListener('paste', h, true)`): xterm.js binds its own `paste` handler
  to the helper textarea and that handler calls `ev.stopPropagation()`
  (`handlePasteEvent`), so a bubbling listener on the container never fires
  while the terminal has focus — i.e. exactly when a user pastes. This was the
  v2.56.16 bug: the upload path existed but was unreachable. Guard:
  `tests/test_terminal_image_paste.py` (source shape) and
  `tests/test_terminal_image_paste_ui.py` (Playwright E2E against `/terminal`).
- A clipboard that carries **both** text and an image (some screenshot tools do
  this) uploads the image; there is no `hasText` short-circuit.
- **Several images in one paste** (or several files dropped at once) are
  uploaded sequentially and their paths joined with spaces into a single
  `term.paste()`; uploads happen one by one so a failure mid-batch reports the
  files already saved. The helper reports progress through `core/progress.js`
  (`startTask`) when a batch has more than one file or exceeds 2 MiB.
- **Drag & drop**: dropping image files on the terminal container uploads them
  exactly like a paste (`dragover` is prevented only for image files, so text
  drags still reach xterm). The Code Editor terminal panel has the same DnD.
- **Quoting**: inserted paths go through `quoteShellPath()` — paths made only
  of `[A-Za-z0-9_@%+=:,./-]` stay unquoted, anything else (spaces, quotes,
  `$`, `;`, …) is single-quoted with the `'\''` idiom, so a path with spaces
  pastes as one shell word instead of executing the second half.
- The `/terminal` PWA menu has a **"Paste image"** button
  (`navigator.clipboard.read()` → first image item → same upload path) for
  phones where synthesising a paste event is not possible; an empty clipboard
  gets an informational toast, no upload.
- Destination: the tmux pane's current directory when known (host/`user:`/
  `sudo:`/`agent:` targets), `/tmp` inside the container for `container:`
  targets (`docker exec -i … cat > /tmp/pasted-*`), else the system temp dir.
- Limits: 10 MiB, `image/png|jpeg|gif|webp|bmp` only (415 otherwise);
  filenames are server-generated `pasted-<timestamp>[-n].<ext>` and never
  overwrite. The file is written by the service account.
- **Cleanup**: every saved file is recorded in a JSON registry
  (`<DATA_DIR>/terminal_pastes.json` via `json_store`, newest last, capped at
  500 entries — overflow files are deleted oldest-first). A sweep deletes
  files older than **24 h** (container targets via `docker exec … rm -f`)
  and runs at startup (lifespan) plus lazily at most every 6 h after any
  upload. The registry only ever removes basenames starting with `pasted-`,
  so it can never touch user files.
- **Admin-only decision** (documented per ticket #74): the endpoint and the
  `/ws/terminal/{target}` socket are both admin-gated (WS close code 4003) —
  a terminal session can run arbitrary commands as the service account, so
  writing files into it for non-admins would be a privilege escalation. The
  Terminal app is hidden for non-admins in `core/registry.js` accordingly;
  there is no per-user paste-image quota.

## Clipboard copy (OSC 52)

- PTY programs (e.g. pi's mouse-selection copy) write `ESC ] 52;c;<base64>`
  to reach the system clipboard; xterm.js ignores OSC 52, so both frontends
  tap the WebSocket stream with `core/osc52-clipboard.js` and decode complete
  sequences (including chunk-split ones) into the browser clipboard —
  `navigator.clipboard` in secure contexts, hidden-textarea +
  `document.execCommand('copy')` fallback on plain HTTP. Only `c` writes are
  acted on. Details: `docs/terminal-pwa.md`, section “Clipboard copy (OSC 52)”.

## Close codes

| Code | Meaning |
|---|---|
| 4001 | auth required (JWT missing/invalid) |
| 4002 | invalid target / agent not installed |
| 4003 | admin access required |
| 4004 | invalid working directory (`cwd` param) |
| 4000 | idle timeout |
| 1013 | too many sessions (global or per user) |
| 1000 | shell exited normally |

Note: `ws.js` treats 4003 as an auth close code (logs WS shares it); the
terminal app suppresses the generic auth-failure message for codes it messages
itself (`ownCloseMsg`).

## File map / status

- [x] `backend/routers/terminal.py` — admin-only targets, tmux persistence +
      reaper, minimal env, add_reader pump, chunked non-blocking input pump,
      per-user limit, idle timeout, 4004, `POST /api/terminal/paste-image`
- [x] `frontend/static/apps/terminal.js` — sid (sessionStorage-persisted),
      close-code mapping, Alt+N / Alt+W tabs, picker via `core/modal.js`
      (`showFormModal`) with user / agent / container groups
- [x] `frontend/static/vendor/xterm/` + `frontend/index.html` — local xterm,
      no CDN; precached in `frontend/sw.js`
- [x] `frontend/static/core/registry.js` — Terminal hidden for non-admins
- [x] `tests/test_terminal.py` — unit coverage (commands, tmux wrapper, env,
      frames, reaper candidates, backpressure marks, admin guard wiring,
      paste-image helpers + route guard)
- [x] `tests/test_terminal_ws.py` — large-paste integrity over the WS and
      paste-image endpoint checks (auth 401, bad target 400, non-image 415,
      valid PNG round-trip)

## Verification

```bash
.venv/bin/python tests/test_terminal.py          # 30 checks, no server needed
```

Manual: open Terminal → run `sleep 300` → kill the WS (DevTools → Network →
offline) → back online → the same `sleep` is still running (`tmux ls` shows
`et-<sid>`). Restart the server mid-session and reconnect — same result.