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
| `sudo` | `sudo /bin/bash --login` (hidden when the service account has no sudo rule) |
| `user:<name>` | `su - <name>` — PAM password prompt inside the PTY |
| `container:<name>` | `docker exec -it <name> /bin/sh -c '…exec bash or sh…'` (bash fallback for alpine/busybox images) |
| `agent:<name>` | allowlisted agent CLI (`pi`, `opencode`, `claude`) with the login user's HOME + a service-owned XDG cache |

## Session persistence (tmux) and reconnect

The frontend generates a stable per-tab session id (`sid`, `crypto.randomUUID`
with an insecure-context fallback) and passes it as `?sid=`. When tmux is
installed and the sid matches `^[A-Za-z0-9_-]{8,64}$`, the target command runs
inside tmux session `et-<sid>` via `tmux new-session -A`:

- WebSocket drop / browser reload → `core/ws.js` reconnects with the same sid →
  **re-attaches to the same shell** (processes and scrollback survive);
- server restart → the tmux server is a separate daemon, sessions survive;
- no tmux or invalid/missing sid → ephemeral direct PTY (the old behavior).

Stale `et-*` sessions unattached for over 24 h are reaped (best-effort) on each
new connection. Reconnect UX: the tab keeps its scrollback (no `term.reset()`),
status shows `disconnected — retrying in Ns`, and tmux's attach redraw restores
the live screen.

## Wire protocol

- Binary frames → raw PTY input; text frames are control messages
  (`{"type":"resize","cols":N,"rows":M}`, `{"type":"ping"}` keepalive — both
  dropped, never typed into the PTY) or verbatim user input.
- PTY output is pumped with `loop.add_reader` + a buffered drain task — no
  blocked executor threads per session.

## Limits and lifecycle

- 32 sessions global, **8 per user**, close 1013 when exceeded.
- Idle timeout: 4 h without client input → notice + close 4000 (tmux keeps the
  work; reconnect re-attaches).
- Session env is built from an allowlist (`PATH`, locale vars) plus
  HOME/USER/LOGNAME of the account the session runs as — **server secrets never
  leak into shells**.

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
      reaper, minimal env, add_reader pump, per-user limit, idle timeout, 4004
- [x] `frontend/static/apps/terminal.js` — sid, close-code mapping, Alt+N /
      Alt+W tabs, picker via `core/modal.js` (`showFormModal`)
- [x] `frontend/static/vendor/xterm/` + `frontend/index.html` — local xterm,
      no CDN; precached in `frontend/sw.js`
- [x] `frontend/static/core/registry.js` — Terminal hidden for non-admins
- [x] `tests/test_terminal.py` — unit coverage (commands, tmux wrapper, env,
      frames, admin guard wiring)

## Verification

```bash
.venv/bin/python tests/test_terminal.py          # 24 checks, no server needed
```

Manual: open Terminal → run `sleep 300` → kill the WS (DevTools → Network →
offline) → back online → the same `sleep` is still running (`tmux ls` shows
`et-<sid>`). Restart the server mid-session and reconnect — same result.