"""EthOS NAS — Browser PTY Terminal Router

WebSocket:
- WS /ws/terminal/{target} — interactive PTY session (raw bytes both ways)

REST:
- GET /api/terminal/options — picker data: eligible login users + sudo availability
- POST /api/terminal/complete — zsh-style suggestions (paths, commands, recent commands)
- POST /api/terminal/history — record a submitted command line (per-user history)

Targets (ALL admin-only — a shell in any of them bypasses path_scope and file
permissions, so non-admins get close 4003):
- host            → /bin/bash --login on the host
- login           → interactive login prompt in the PTY: asks for the login
                    name, then `su - <name>` asks for the password (typed in
                    the terminal); retries on failure
- sudo            → sudo /bin/bash --login
- user:<name>     → su - <name> (interactive PAM login as another system user)
- container:<name> → docker exec -it <name> (bash when present, else sh)
- agent:<name>    → an AI agent CLI from AGENT_COMMANDS (pi / opencode / claude),
                    started in `cwd` with HOME pointing at the logged-in user's
                    home so it finds that user's credentials.

Session persistence (tmux):
- When tmux is installed and the client passes a valid `sid` query param, the
  command runs inside a persistent tmux session named `et-<sid>`
  (`new-session -A` re-attaches). The shell then survives WebSocket
  disconnects, browser reloads and server restarts — reconnecting with the
  same sid restores the running processes and scrollback. Without tmux (or
  without a usable sid) the session is ephemeral, as before. Stale `et-*`
  sessions unattached for over TMUX_REAP_AGE_S are reaped on each connect.

Wire protocol:
- Binary frames  → raw PTY input (keyboard data from xterm.js)
- Text frame     → control message {"type":"resize","cols":N,"rows":M}
                   Any other text is written to the PTY verbatim.

Shell integration (command-finished alerts, docs/terminal-pwa.md):
- Bash-based sessions get `PROMPT_COMMAND` injected through the session env
  (bash imports shell variables from its environment; the NAS profiles do not
  overwrite it). After every command bash emits an invisible OSC marker
  (ESC + `]ethos-done;<exit-code>` + BEL) that the /terminal PWA parses to alert on long
  commands. `sudo`/`su -` reset the environment, so those targets simply never
  emit the marker (best-effort by design); agent targets run a CLI directly and
  have no shell at all.

Query params:
- token  → JWT (required; a browser session cookie is accepted as fallback,
           same pattern as `_get_token` in backend/main.py)
- sid    → optional stable session id (frontend generates one per tab);
           enables tmux persistence when valid
- cwd    → optional working directory for the shell (absolute path, must exist).
           Ignored for container targets. Invalid value → close 4004.

Close codes:
- 4001 auth required · 4002 invalid target · 4003 admin access required
- 4004 invalid working directory · 4000 idle timeout · 1013 too many sessions
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import tempfile
import time
from pathlib import Path

try:
    import fcntl
    import pty
    import pwd
    import termios
except ImportError:
    fcntl = pwd = pty = termios = None

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

logger = logging.getLogger("ethos-nas.routers.terminal")
router = APIRouter()

_VALID_CONTAINER = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-]{0,62}$")
_VALID_USERNAME = re.compile(r"^[a-z_][a-z0-9._-]{0,31}$")
_VALID_SID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

MAX_COLS = 500
MAX_ROWS = 200

AGENT_COMMANDS = {
    "pi": "pi",
    "opencode": "opencode",
    "claude": "claude",
}
AGENT_LABELS = {
    "pi": "PI agent",
    "opencode": "opencode",
    "claude": "Claude Code",
}

MAX_SESSIONS = 32
MAX_SESSIONS_PER_USER = 8
IDLE_TIMEOUT_S = 4 * 3600  # no client input for 4 h → close (tmux keeps the work)
IDLE_CHECK_INTERVAL_S = 60
TMUX_SESSION_PREFIX = "et-"
TMUX_REAP_AGE_S = 24 * 3600  # reap unattached et-* sessions idle over 24 h
PTY_READ_CHUNK = 65536
# The tty line discipline only buffers ~4 KiB of input, so a large paste (a
# whole file, a long log) must be written to the PTY master in small chunks
# with backpressure instead of one big blocking write.
PTY_WRITE_CHUNK = 2048
# Backpressure water marks for PTY output: reads pause above the high mark and
# resume once the drain task brings the buffer below the low mark, so a stalled
# client cannot make out_buf grow without bound.
PTY_BUF_HIGH_S = 8 * 1024 * 1024
PTY_BUF_LOW_S = 2 * 1024 * 1024

# Only these are inherited from the server environment; everything else
# (secrets, tokens, service config) stays out of user shells.
_SAFE_ENV_KEYS = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE")

_active_sessions = 0
_user_sessions: dict[str, int] = {}

_TMUX_PATH: str | None = None
_TMUX_PROBED = False


def _tmux_path() -> str | None:
    """Path to the tmux binary (probed once), or None when unavailable."""
    global _TMUX_PATH, _TMUX_PROBED
    if not _TMUX_PROBED:
        _TMUX_PATH = shutil.which("tmux")
        _TMUX_PROBED = True
    return _TMUX_PATH


def _tmux_prefix() -> list[str]:
    """argv prefix for every tmux invocation ([] when tmux is unavailable).

    Prefers the dedicated EthOS terminal server (``deploy/ethos-terminal.service``,
    socket ``settings.TMUX_SOCKET``): that tmux server lives in its own systemd
    cgroup, so ``et-*`` sessions survive ethos-nas restarts — the NAS unit runs
    ``KillMode=mixed`` and would otherwise SIGKILL a backend-spawned server.
    The EthOS socket is used when the socket file exists (server running) or its
    directory does (unit installed, server momentarily restarting — tmux then
    binds that path and the unit's watchdog adopts it). Otherwise tmux's default
    socket is used, exactly the old behaviour.
    """
    tmux = _tmux_path()
    if not tmux:
        return []
    from backend.config import settings

    sock = Path(settings.TMUX_SOCKET)
    if sock.exists() or sock.parent.is_dir():
        return [tmux, "-S", str(sock)]
    return [tmux]


def _check_user_target(name: str) -> tuple[bool, str]:
    """Validate a `user:<name>` target.

    Returns (ok, reason). The user must exist and have an interactive shell,
    mirroring the PAM-login eligibility rules so the picker and the WS agree.
    """
    if pwd is None:
        return False, "user lookup unavailable on this platform"
    if not _VALID_USERNAME.match(name):
        return False, f"invalid username '{name}'"
    try:
        entry = pwd.getpwnam(name)
    except KeyError:
        return False, f"user '{name}' does not exist"
    from backend.routers.auth_pam import VALID_SHELLS

    if entry.pw_shell not in VALID_SHELLS:
        return False, f"user '{name}' has no interactive shell ({entry.pw_shell})"
    return True, ""


def _validate_cwd(cwd: str) -> str | None:
    """Validate an optional working-directory parameter.

    Returns the resolved absolute path if `cwd` is an absolute path that
    exists as a directory, else None. The NAS gives the OS-level access
    control the final say (same policy as file paths — no allowlist).
    """
    if not cwd or not cwd.startswith("/"):
        return None
    resolved = os.path.abspath(cwd)
    if not os.path.isdir(resolved):
        return None
    return resolved


def _agent_binary(name: str) -> str | None:
    """Path to an allowlisted agent CLI, or None when unknown/not installed."""
    binary = AGENT_COMMANDS.get(name)
    return shutil.which(binary) if binary else None


def _agent_session_dir(username: str) -> str | None:
    """Writable ``--session-dir`` for an agent whose own store is read-only.

    In production the server runs as the ``ethos-nas`` service account while the
    agent's config lives in the *login user's* home. Reading that config usually
    works (world-readable files), but creating session folders there does not
    unless the operator granted ACLs — the agent then dies with
    ``EACCES: mkdir /home/ethos-nas/.pi/...``. Fall back to a service-owned
    directory under DATA_DIR so the chat still starts (docs/agent-chat.md).
    Returns None when the user's own store is usable.
    """
    home = ""
    if pwd is not None:
        try:
            home = pwd.getpwnam(username).pw_dir
        except KeyError:
            home = ""
    if home:
        agent_dir = os.path.join(home, ".pi", "agent")
        try:
            if os.path.isdir(agent_dir) and os.access(agent_dir, os.W_OK):
                return None
        except OSError:
            logger.debug("agent session dir check failed for %r", agent_dir, exc_info=True)
    try:
        from backend.config import settings

        fallback = Path(settings.DATA_DIR) / "agent-sessions" / (username or "unknown")
        fallback.mkdir(parents=True, exist_ok=True)
        os.chmod(fallback, 0o700)
        return str(fallback)
    except OSError as exc:
        logger.error("agent session dir: cannot prepare fallback for %r: %s", username, exc)
        return None


def _prepare_agent_env(username: str, env: dict) -> None:
    """Environment for an agent CLI: the user's config, a writable cache.

    ``HOME`` must point at the *login user's* home so the CLI finds their
    credentials/models. Their `~/.cache` is usually 0700 and therefore not
    writable by the service account, while extensions (jiti) insist on writing
    a cache — so `XDG_CACHE_HOME` is redirected into a service-owned directory.
    """
    if pwd is not None:
        try:
            entry = pwd.getpwnam(username)
            env["HOME"] = entry.pw_dir
            env["USER"] = username
            env["LOGNAME"] = username
        except KeyError:
            logger.warning("Agent session: no passwd entry for %r; keeping service HOME", username)
    try:
        from backend.config import settings

        cache = Path(settings.DATA_DIR) / "agent-cache" / (username or "unknown")
        cache.mkdir(parents=True, exist_ok=True)
        os.chmod(cache, 0o700)
        env["XDG_CACHE_HOME"] = str(cache)
    except OSError as exc:
        logger.warning("Agent session: cannot prepare cache dir for %r: %s", username, exc)


# Shell-integration marker for command-finished alerts (docs/terminal-pwa.md).
# Bash imports PROMPT_COMMAND from the environment and evaluates it after every
# command; the printf captures $? directly (a function wrapper would reset $? to
# 0 — the redefinition itself is a command). The OSC string is invisible in any
# terminal emulator. Verified against a real PTY: exit codes arrive intact.
_DONE_MARKER_PROMPT_COMMAND = 'printf "\\033]ethos-done;%s\\007" "$?"'


def _build_env(target: str, username: str) -> dict:
    """Minimal environment for a session — never leak server secrets.

    Only an allowlist of locale/PATH vars is inherited from the server
    process; HOME/USER/LOGNAME point at the account the session actually runs
    as (the target user for `user:`/`agent:`, the service account otherwise).
    Agent CLIs get their extra cache/session overrides on top.
    """
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env["TERM"] = "xterm-256color"
    env["SHELL"] = "/bin/bash"
    login_user = username if target.startswith(("user:", "agent:")) else ""
    entry = None
    if pwd is not None:
        try:
            entry = pwd.getpwnam(login_user) if login_user else pwd.getpwuid(os.getuid())
        except (KeyError, AttributeError):
            entry = None
    if entry is not None:
        env["HOME"] = entry.pw_dir
        env["USER"] = entry.pw_name
        env["LOGNAME"] = entry.pw_name
    if target.startswith("agent:"):
        # No shell — the CLI runs directly; "finished" == session end (close 1000).
        return env
    # Bash-based target: inject the invisible command-finished marker. sudo/su
    # reset the environment, so those targets degrade to no per-command alerts
    # (session-end alerts still work) — see docs/terminal-pwa.md.
    env["PROMPT_COMMAND"] = _DONE_MARKER_PROMPT_COMMAND
    return env


def _validate_target(target: str) -> bool:
    """Return True if the terminal target is on the allowlist."""
    if target in ("host", "sudo", "login"):
        return True
    if target.startswith("container:"):
        name = target.split(":", 1)[1]
        return bool(_VALID_CONTAINER.match(name))
    if target.startswith("user:"):
        ok, _reason = _check_user_target(target.split(":", 1)[1])
        return ok
    if target.startswith("agent:"):
        return _agent_binary(target.split(":", 1)[1]) is not None
    return False


def _build_cmd(target: str, username: str = "") -> list[str]:
    """Build the subprocess command for the given target."""
    if target == "host":
        return ["/bin/bash", "--login"]
    if target == "login":
        # Terminal-native login (PWA): the prompt and the password are handled
        # inside the PTY, so nothing is collected or stored by the frontend.
        script = (
            "while :; do "
            "printf 'login: '; "
            "IFS= read -r __u || exit 0; "
            '[ -n "$__u" ] || continue; '
            'if su - "$__u"; then exit 0; fi; '
            "printf 'Login failed — try again.\\n'; "
            "done"
        )
        return ["/bin/bash", "--noprofile", "--norc", "-c", script]
    if target == "sudo":
        return ["sudo", "/bin/bash", "--login"]
    if target.startswith("user:"):
        name = target.split(":", 1)[1]
        return ["su", "-", name]
    if target.startswith("container:"):
        name = target.split(":", 1)[1]
        # Not every image ships bash (alpine/busybox) — fall back to sh.
        return [
            "docker",
            "exec",
            "-it",
            name,
            "/bin/sh",
            "-c",
            "if [ -x /bin/bash ]; then exec /bin/bash; else exec /bin/sh; fi",
        ]
    if target.startswith("agent:"):
        name = target.split(":", 1)[1]
        binary = _agent_binary(name)
        if not binary:
            raise ValueError(f"agent '{name}' is not installed on this server")
        args = [binary]
        if name == "pi":
            session_dir = _agent_session_dir(username)
            if session_dir:
                logger.info(
                    "agent %s: %s/.pi is not writable for the server account — using --session-dir %s",
                    name,
                    username,
                    session_dir,
                )
                args += ["--session-dir", session_dir]
        return args
    return ["/bin/bash", "--login"]


def _build_session_cmd(target: str, username: str, sid: str, cwd: str | None) -> tuple[list[str], str | None]:
    """Build the subprocess argv for a session.

    Returns ``(argv, tmux_session_name)``. When tmux is installed and the
    client supplied a valid ``sid``, the command runs inside a persistent tmux
    session (``et-<sid>``): ``new-session -A`` creates it once and re-attaches
    on every reconnect, so the shell survives WebSocket drops, browser reloads
    and server restarts (the latter via the dedicated ethos-terminal.service
    server — see ``_tmux_prefix``). Without tmux or without a usable sid the
    session is ephemeral (direct Popen), exactly as before.
    """
    cmd = _build_cmd(target, username)
    prefix = _tmux_prefix() if _VALID_SID.match(sid or "") else []
    if not prefix:
        return cmd, None
    session_name = f"{TMUX_SESSION_PREFIX}{sid}"
    argv = [*prefix, "new-session", "-A", "-s", session_name]
    if cwd and not target.startswith("container:"):
        argv += ["-c", cwd]
    # tmux executes the remaining argument through a shell — quote it safely.
    argv.append(shlex.join(cmd))
    return argv, session_name


def _reap_candidates(lines: list[str], now: float) -> list[tuple[str, float]]:
    """Pure parsing helper: stale `et-*` sessions from `tmux ls -F` output.

    Input lines are ``name\tactivity\tattached``. Staleness is measured with
    ``#{session_activity}`` (last activity), **not** creation time — a session
    used yesterday must survive when it detaches today. Attached sessions are
    never reaped, however old they are.
    """
    candidates: list[tuple[str, float]] = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, activity_s, attached = parts
        if not name.startswith(TMUX_SESSION_PREFIX) or attached != "0":
            continue
        try:
            age = now - int(activity_s)
        except ValueError:
            continue
        if age > TMUX_REAP_AGE_S:
            candidates.append((name, age))
    return candidates


def _reap_tmux_sessions() -> None:
    """Kill stale EthOS tmux sessions (unattached `et-*` idle over 24 h).

    Runs on every new terminal connection; failures are non-fatal (a missing
    tmux server just means there is nothing to reap).
    """
    prefix = _tmux_prefix()
    if not prefix:
        return
    try:
        out = subprocess.run(
            [*prefix, "ls", "-F", "#{session_name}\t#{session_activity}\t#{session_attached}"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("tmux reaper: cannot list sessions: %s", exc)
        return
    if out.returncode != 0:
        return  # no tmux server running / no sessions — nothing to do
    now = time.time()
    for name, age in _reap_candidates(out.stdout.splitlines(), now):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([*prefix, "kill-session", "-t", name], capture_output=True, timeout=5.0, check=False)
        logger.info("Reaped stale terminal session %s (%.0f h idle)", name, age / 3600)

def _capture_tmux_pane(tmux_session: str) -> str:
    """Return existing tmux pane content for attach-time scrollback (#740).

    Captures the pane with `tmux capture-pane -p -t <session>`. This restores
    scrollback history for xterm.js now that alternate-screen sequences are
    stripped client-side. Errors are ignored — the live PTY stream still starts.
    """
    prefix = _tmux_prefix()
    if not prefix:
        return ""
    try:
        out = subprocess.run(
            [*prefix, "capture-pane", "-p", "-t", tmux_session],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if out.returncode != 0 or not out.stdout:
        return ""
    return out.stdout


async def _send_tmux_capture(websocket, tmux_session: str) -> None:
    """Send existing tmux pane content to the client on attach (#740)."""
    try:
        history = await asyncio.to_thread(_capture_tmux_pane, tmux_session)
        if history:
            # Client writes this before live PTY output arrives.
            await websocket.send_text(history)
    except Exception as exc:
        # Client may have disconnected during capture; non-fatal.
        logger.debug("tmux capture-pane injection skipped: %s", exc)


def _ensure_tmux_clipboard(attempts: int = 6, delay: float = 0.25) -> bool:
    """Make the EthOS tmux server accept OSC 52 clipboard writes from panes.

    tmux's default ``set-clipboard`` is ``external``: programs inside a pane
    (pi, vim, shells with bracketed copy) emit ``ESC ] 52;c;<base64>`` to copy
    their selection, but tmux *silently drops* it unless the option is ``on``
    (input.c ``input_osc_52``: ``if (state != 2) return;``). The browser side
    taps those sequences off the PTY stream (core/osc52-clipboard.js), so with
    the default the "Copied" hint fires while the clipboard stays empty.

    ``set -s set-clipboard on`` is a server option: it applies once and lasts
    for the server's lifetime, so this is idempotent and cheap. Called right
    after ``new-session`` spawns the server — which needs a few ms to bind its
    socket — hence the bounded retry loop; a non-zero rc every time (server
    never came up) or a missing tmux is non-fatal.

    Returns True once the option is applied (or tmux is absent and there is
    nothing to do).
    """
    prefix = _tmux_prefix()
    if not prefix:
        return True
    last_err = ""
    for attempt in range(attempts):
        try:
            out = subprocess.run(
                [*prefix, "set", "-s", "set-clipboard", "on"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("tmux set-clipboard: cannot apply option: %s", exc)
            return False
        if out.returncode == 0:
            return True
        last_err = out.stderr.strip()
        # Server not up yet (new-session just forked it) — retry briefly.
        if attempt + 1 < attempts:
            time.sleep(delay)
    logger.debug("tmux set-clipboard skipped after %d attempts: %s", attempts, last_err)
    return False


def _read_resize(text: str) -> tuple[tuple[int, int] | None, bool]:
    """Classify a text frame as a resize control message.

    Returns ``(size, is_control)``:
    * ``((cols, rows), True)`` — valid resize, apply it;
    * ``(None, True)``         — a resize frame with unusable geometry: drop it;
      a ``{"type":"ping"}`` keepalive frame: drop it. Both must NEVER be
      written to the PTY, otherwise the JSON lands in the shell/agent prompt
      as text (the frontend heartbeat used to do exactly that);
    * ``(None, False)``        — not a control message, i.e. typed user input.
    """
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None, False
    if not isinstance(obj, dict):
        return None, False
    kind = obj.get("type")
    if kind == "ping":
        return None, True
    if kind != "resize":
        return None, False
    try:
        cols = int(obj.get("cols", 0))
        rows = int(obj.get("rows", 0))
    except (TypeError, ValueError):
        return None, True
    if not (1 <= cols <= MAX_COLS and 1 <= rows <= MAX_ROWS):
        logger.warning("Ignoring out-of-range terminal resize: %dx%d", cols, rows)
        return None, True
    return (cols, rows), True


def _apply_resize(fd: int, cols: int, rows: int) -> None:
    if fcntl is None or termios is None:
        raise OSError("PTY resize not supported on this platform")
    fcntl.ioctl(
        fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", rows, cols, 0, 0),
    )


def _pty_preexec() -> None:
    """Make the PTY the controlling terminal of the child session.

    ``Popen(start_new_session=True)`` already calls ``setsid()`` in the child,
    but a new session starts *without* a controlling terminal.  Interactive
    programs then cannot manage job control: bash prints

        cannot set terminal process group …: Inappropriate ioctl for device
        no job control in this shell

    and this hits especially hard for ``user:<name>`` sessions, where ``su``
    sits between the PTY and the login shell.  Popen redirects fds before
    running preexec_fn, so fd 0 is already the PTY slave here; TIOCSCTTY
    makes it the controlling terminal for the whole session.

    Note: ``preexec_fn`` is documented as unsafe in multi-threaded processes;
    the risk is accepted here because Popen is only ever called from the
    event-loop thread and the child execs immediately.
    """
    if fcntl is None or termios is None:
        return
    with contextlib.suppress(OSError):
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _get_pgid(pid: int) -> int | None:
    """Process group id for the session, or None if the process is already gone."""
    with contextlib.suppress(ProcessLookupError, OSError):
        return os.getpgid(pid)
    return None


def _terminate_session(proc: subprocess.Popen) -> None:
    """Terminate the shell's whole process group (SIGTERM → SIGKILL).

    The session runs in its own session/process group (start_new_session=True),
    so background children of the shell (top, vim, sleep …) are reaped too.
    With tmux persistence this only kills the *client* process — the tmux
    server keeps the session alive for the next attach.
    """
    pgid = _get_pgid(proc.pid)

    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        logger.warning("Terminal process %s ignored SIGTERM; sending SIGKILL", proc.pid)
        if pgid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()

    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        logger.error("Terminal process %s still alive after SIGKILL", proc.pid)


def _sudo_shell_capability() -> tuple[bool, str]:
    """Whether `sudo /bin/bash --login` can work for the user running this process.

    The dedicated service account (nologin shell) has no sudo rule for a shell —
    by design (see docs/service-user.md); the UI should hide the option and point
    at 'Log in as user' instead. Interactive dev accounts keep it.
    """
    try:
        uid = os.getuid()
    except AttributeError:
        return True, ""
    if uid == 0:
        return True, "running as root"
    if pwd is None:
        return False, "user lookup unavailable on this platform"
    try:
        entry = pwd.getpwuid(uid)
    except KeyError:
        return False, "unknown process user — sudo shell unavailable"
    if os.path.basename(entry.pw_shell or "") in ("nologin", "false"):
        return (
            False,
            f"server runs as service account '{entry.pw_name}' without a login shell — use 'Log in as user' instead",
        )
    return True, ""


_SUDO_CAPABILITY = _sudo_shell_capability()


def _admin_only(request: Request) -> dict:
    """Route guard: lazy import keeps this module free of an auth import cycle."""
    from backend.routers.auth import require_admin

    return require_admin(request)


@router.get("/api/terminal/options", dependencies=[Depends(_admin_only)])
async def terminal_options() -> dict:
    """Return picker data for the Terminal app (admin-only).

    `users` mirrors PAM-login eligibility (UID >= 1000, interactive shell) so the
    'Log in as user' dropdown only offers accounts a user could actually log in
    as. `sudo_available` reflects whether the process's own account may open a
    sudo shell (no for the dedicated service account).
    """
    from backend.routers.auth_pam import _get_eligible_system_users

    users = await asyncio.to_thread(_get_eligible_system_users)
    try:
        server_user = pwd.getpwuid(os.getuid()).pw_name if pwd is not None else ""
    except (KeyError, AttributeError):
        server_user = ""
    return {
        "users": users,
        "server_user": server_user,
        "sudo_available": _SUDO_CAPABILITY[0],
        "sudo_reason": _SUDO_CAPABILITY[1],
        "agents": [
            {"name": name, "label": AGENT_LABELS.get(name, name), "path": path}
            for name in AGENT_COMMANDS
            if (path := _agent_binary(name))
        ],
    }


# ── zsh-style completion + recent-command history ───────────────────────
# The /terminal PWA shows live suggestions while typing (paths, command
# names, recent commands) through these two admin-only endpoints. Completion
# only lists names (os.scandir) and never runs a shell; unreadable directories
# degrade to "no suggestions" instead of an error.


class TerminalCompleteRequest(BaseModel):
    target: str = "host"
    sid: str = ""
    line: str = ""
    cursor: int | None = None


class TerminalHistoryRequest(BaseModel):
    command: str = ""


_TERM_HISTORY_CAP = 500
_TERM_HISTORY_MAX_CMD = 4096
_TERM_COMPLETE_LIMIT = 40
_SHELL_BUILTINS = (
    "alias",
    "bg",
    "bind",
    "builtin",
    "cd",
    "clear",
    "command",
    "declare",
    "dirs",
    "disown",
    "echo",
    "enable",
    "eval",
    "exec",
    "exit",
    "export",
    "false",
    "fc",
    "fg",
    "getopts",
    "hash",
    "help",
    "history",
    "jobs",
    "kill",
    "let",
    "local",
    "logout",
    "popd",
    "printf",
    "pushd",
    "pwd",
    "read",
    "readonly",
    "return",
    "set",
    "shift",
    "shopt",
    "source",
    "suspend",
    "test",
    "times",
    "trap",
    "true",
    "type",
    "typeset",
    "ulimit",
    "umask",
    "unalias",
    "unset",
    "wait",
)


def _terminal_history_store():
    """Per-user terminal command history store (dict: username -> [commands])."""
    from backend.config import settings
    from backend.services import json_store

    return json_store.get(settings.DATA_DIR / "terminal_history.json", dict)


def _load_history(username: str) -> list[str]:
    """Stored command lines for `username`, oldest first (never raises)."""
    data = _terminal_history_store().load()
    entries = data.get(username) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, str)]


def _record_history(username: str, command: str) -> bool:
    """Append one command line to the per-user history (capped, deduped)."""
    command = (command or "").strip()
    if not command:
        return False
    command = command[:_TERM_HISTORY_MAX_CMD]

    def mutate(data) -> None:
        if not isinstance(data, dict):
            logger.warning("terminal history store has unexpected shape (%s) — not recording", type(data).__name__)
            return
        entries = data.get(username)
        if not isinstance(entries, list):
            entries = []
        # Skip consecutive duplicates (bash HISTIGNORE=ignoredups behaviour).
        if not entries or entries[-1] != command:
            entries.append(command)
        del entries[:-_TERM_HISTORY_CAP]
        data[username] = entries

    _terminal_history_store().update(mutate)
    return True


def _line_context(line: str, cursor: int | None = None) -> tuple[str, str, bool]:
    """Return (text_before_cursor, current_word, is_command_position).

    Minimal readline model: the word being completed starts after the last
    whitespace; a word after `|`, `&&`, `;`, `&`, `(` or a backtick starts a new
    command (so it is completed from PATH, not from files).
    """
    text = line or ""
    if cursor is not None and cursor >= 0:
        text = text[:cursor]
    i = len(text)
    while i > 0 and text[i - 1] not in " \t":
        i -= 1
    word = text[i:]
    before = text[:i].strip()
    cmd_pos = before == "" or before.endswith(("|", "&", ";", "(", "`", "$("))
    return text, word, cmd_pos


def _path_candidates(word: str, cwd: str, home: str, limit: int = _TERM_COMPLETE_LIMIT) -> list[dict]:
    """Filesystem path completions for the token `word` (no shell involved)."""
    if not word:
        return []
    if word.startswith("~"):
        if word == "~":
            return [{"value": "~/", "label": "~/", "kind": "dir", "replace": "word"}]
        if not word.startswith("~/"):
            return []  # ~otheruser is not resolved server-side
    if "/" in word:
        slash = word.rfind("/")
        typed_dir, prefix = word[: slash + 1], word[slash + 1 :]
    else:
        typed_dir, prefix = "", word
    if typed_dir.startswith("~/"):
        scan_dir = home + typed_dir[1:]
    elif typed_dir.startswith("/"):
        scan_dir = typed_dir
    else:
        scan_dir = os.path.join(cwd, typed_dir) if typed_dir else cwd
    scan_dir = os.path.abspath(scan_dir)
    show_hidden = prefix.startswith(".")
    entries: list[tuple[str, bool]] = []
    try:
        with os.scandir(scan_dir) as it:
            for entry in it:
                name = entry.name
                if not name.startswith(prefix):
                    continue
                if name.startswith(".") and not show_hidden:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    is_dir = False
                entries.append((name, is_dir))
    except OSError as exc:
        # Unreadable directory (EACCES for the service account etc.): no
        # suggestions — this is not an error for the caller.
        logger.debug("completion: cannot list %s: %s", scan_dir, exc)
        return []
    dirs = sorted({name for name, is_dir in entries if is_dir}, key=str.lower)
    files = sorted({name for name, is_dir in entries if not is_dir}, key=str.lower)
    out: list[dict] = []
    for name in dirs + files:
        is_dir = name in dirs
        suffix = "/" if is_dir else ""
        out.append(
            {
                "value": f"{typed_dir}{name}{suffix}",
                "label": f"{name}{suffix}",
                "kind": "dir" if is_dir else "file",
                "replace": "word",
            }
        )
        if len(out) >= limit:
            break
    return out


def _command_candidates(prefix: str, limit: int = _TERM_COMPLETE_LIMIT) -> list[dict]:
    """Executables from $PATH (+ shell builtins) starting with `prefix`."""
    if not prefix or "/" in prefix:
        return []
    names: set[str] = {name for name in _SHELL_BUILTINS if name.startswith(prefix)}
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if not entry.name.startswith(prefix) or entry.name in names:
                        continue
                    try:
                        if entry.is_file(follow_symlinks=True) and os.access(entry.path, os.X_OK):
                            names.add(entry.name)
                    except OSError:
                        continue
        except OSError:
            continue
        if len(names) >= limit * 4:
            break
    return [
        {"value": name, "label": name, "kind": "command", "replace": "word"}
        for name in sorted(names, key=str.lower)[:limit]
    ]


def _history_matches(entries: list[str], typed: str, limit: int = 8) -> list[dict]:
    """Recent command lines starting with the already-typed line (newest first)."""
    typed = (typed or "").strip()
    if not typed:
        return []
    picked: list[str] = []
    seen: set[str] = set()
    for command in reversed(entries):
        if command.startswith(typed) and command != typed and command not in seen:
            seen.add(command)
            picked.append(command)
            if len(picked) >= limit:
                break
    return [{"value": command, "label": command, "kind": "history", "replace": "line"} for command in picked]


def _complete_line(
    line: str,
    cursor: int | None,
    cwd: str,
    home: str,
    history: list[str],
    limit: int = _TERM_COMPLETE_LIMIT,
) -> tuple[str, bool, list[dict]]:
    """Pure completion model — returns (word, cmd_pos, suggestions)."""
    raw_before, word, cmd_pos = _line_context(line, cursor)
    suggestions: list[dict] = []
    # Full-line history matches only while the word is still being typed.
    if raw_before.strip() and not raw_before.endswith((" ", "\t")):
        suggestions.extend(_history_matches(history, raw_before.strip()))
    if word:
        if cmd_pos and "/" not in word and not word.startswith("~"):
            suggestions.extend(_command_candidates(word, limit))
        else:
            suggestions.extend(_path_candidates(word, cwd, home, limit))
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in suggestions:
        key = (item["kind"], item["value"])
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= limit:
            break
    return word, cmd_pos, out


def _session_home(target: str) -> str:
    """Home directory of the account the session runs as (completion cwd fallback)."""
    home = ""
    if pwd is not None:
        name = target.split(":", 1)[1] if target.startswith(("user:", "agent:")) else ""
        try:
            entry = pwd.getpwnam(name) if name else pwd.getpwuid(os.getuid())
            home = entry.pw_dir
        except KeyError:
            home = ""
    return home or os.path.expanduser("~")


@router.post("/api/terminal/complete")
async def terminal_complete(payload: TerminalCompleteRequest, current: dict = Depends(_admin_only)) -> dict:
    """Live completion for the /terminal PWA (admin-only).

    Returns path, command and recent-command candidates for the word under the
    cursor. The working directory comes from the session's tmux pane when
    known, else the target account's home. Listing failures degrade to an empty
    list — the caller never sees a filesystem error.
    """
    if not _validate_target(payload.target):
        raise HTTPException(status_code=400, detail="Invalid terminal target")
    if len(payload.line) > _TERM_HISTORY_MAX_CMD:
        raise HTTPException(status_code=400, detail="Terminal input line is too long")
    username = (current or {}).get("username") or "?"
    home = await asyncio.to_thread(_session_home, payload.target)
    cwd = await asyncio.to_thread(_pane_current_path, payload.sid)
    if not cwd:
        cwd = home or tempfile.gettempdir()
    history = await asyncio.to_thread(_load_history, username)
    word, cmd_pos, suggestions = _complete_line(payload.line, payload.cursor, cwd, home, history)
    return {"cwd": cwd, "word": word, "command_position": cmd_pos, "suggestions": suggestions}


@router.post("/api/terminal/history")
async def terminal_history_record(payload: TerminalHistoryRequest, current: dict = Depends(_admin_only)) -> dict:
    """Record one submitted command line in the caller's terminal history."""
    username = (current or {}).get("username") or "?"
    recorded = await asyncio.to_thread(_record_history, username, payload.command)
    return {"ok": True, "recorded": recorded}


# ── Clipboard image paste ────────────────────────────────────────────────
# The Terminal app intercepts clipboard pastes that carry an image (no text),
# uploads it here and inserts the returned path into the prompt. Container
# targets get the file inside the container (/tmp); every other target gets it
# in the tmux pane's current directory when known, else the system temp dir.
_PASTE_IMAGE_MAX_S = 10 * 1024 * 1024
_PASTE_IMAGE_EXTS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}


def _pane_current_path(sid: str) -> str | None:
    """The tmux pane's current directory for `sid`, if that session exists."""
    prefix = _tmux_prefix() if _VALID_SID.match(sid or "") else []
    if not prefix:
        return None
    try:
        out = subprocess.run(
            [*prefix, "display-message", "-p", "-t", f"{TMUX_SESSION_PREFIX}{sid}", "#{pane_current_path}"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    path = out.stdout.strip()
    return path if path.startswith("/") and os.path.isdir(path) else None


def _unique_paste_name(directory: str, ext: str) -> str:
    """`pasted-<timestamp>[-n].<ext>` — never overwrites an existing file."""
    base = f"pasted-{time.strftime('%Y%m%d-%H%M%S')}"
    name = f"{base}.{ext}"
    n = 1
    while os.path.exists(os.path.join(directory, name)):
        name = f"{base}-{n}.{ext}"
        n += 1
    return name


def _write_paste_image(directory: str, ext: str, data: bytes) -> str:
    """Write `data` under `directory` with a unique pasted-* name; returns the path."""
    name = _unique_paste_name(directory, ext)
    dest = os.path.join(directory, name)
    try:
        with open(dest, "wb") as fh:  # noqa: PTH123 — plain temp-dir write, no state JSON involved
            fh.write(data)
    except OSError as exc:
        logger.error("Terminal image paste: cannot write %s: %s", dest, exc)
        raise
    return dest


def _write_paste_image_container(container: str, ext: str, data: bytes) -> str:
    """Pipe `data` into a file inside the container via `docker exec -i`.

    The filename is server-generated (timestamp + fixed extension), so the
    `sh -c` body contains no client-controlled text. Returns the in-container
    path (/tmp/pasted-*.ext).
    """
    name = _unique_paste_name("/tmp", ext)  # host-side uniqueness is best-effort only
    result = subprocess.run(
        ["docker", "exec", "-i", container, "/bin/sh", "-c", f"cat > /tmp/{name}"],
        input=data,
        capture_output=True,
        timeout=30.0,
        check=False,
    )
    if result.returncode != 0:
        raise OSError(f"docker exec failed (exit {result.returncode})")
    return f"/tmp/{name}"


@router.post("/api/terminal/paste-image", dependencies=[Depends(_admin_only)])
async def terminal_paste_image(
    target: str = Form(...),
    sid: str = Form(""),
    file: UploadFile | None = None,
) -> dict:
    """Save a clipboard image for a Terminal session and return its path.

    Admin-only, same trust level as the terminal WebSocket itself. The image
    lands in the session's current directory (host targets, when the tmux pane
    path is known), inside the container (`container:` targets) or in the
    system temp dir as a fallback. The client inserts the returned path into
    the prompt — nothing is executed.
    """
    if not _validate_target(target):
        raise HTTPException(status_code=400, detail="Invalid terminal target")
    if file is None:
        raise HTTPException(status_code=422, detail="No image provided")

    ext = _PASTE_IMAGE_EXTS.get((file.content_type or "").lower())
    if ext is None:
        raise HTTPException(status_code=415, detail=f"Unsupported image type {file.content_type!r}")

    data = await file.read(_PASTE_IMAGE_MAX_S + 1)
    if len(data) > _PASTE_IMAGE_MAX_S:
        raise HTTPException(status_code=413, detail="Image exceeds the 10 MiB paste limit")
    if not data:
        raise HTTPException(status_code=422, detail="Empty image")

    try:
        if target.startswith("container:"):
            path = await asyncio.to_thread(_write_paste_image_container, target.split(":", 1)[1], ext, data)
        else:
            directory = _pane_current_path(sid) or tempfile.gettempdir()
            path = await asyncio.to_thread(_write_paste_image, directory, ext, data)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Terminal image paste failed for %s: %s", target, exc, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Could not save the image: {exc}") from exc

    logger.info("Terminal image paste: target=%s path=%s (%d bytes)", target, path, len(data))
    record_paste(path, target.split(":", 1)[1] if target.startswith("container:") else None)
    _maybe_sweep_pastes()
    return {"path": path}


# ── pasted-* cleanup (TTL registry) ──────────────────────────────────────
# Pasted images land in arbitrary places (the tmux pane's cwd, the system temp
# dir, a container's /tmp), so the retention service's DATA_DIR sweep cannot
# see them. Every successful paste is recorded in a small JSON registry and a
# sweep deletes entries older than _PASTE_TTL_S — at startup (main.py lifespan)
# and lazily between pastes. Only server-generated `pasted-*` names are ever
# removed, never user files.

_PASTE_TTL_S = 24 * 3600
_PASTE_REGISTRY_KEEP = 500  # registry cap; trimmed (oldest) entries are deleted too
_PASTE_SWEEP_INTERVAL_S = 6 * 3600
_last_paste_sweep = 0.0


def _pastes_store():
    from backend.config import settings
    from backend.services import json_store

    return json_store.get(settings.DATA_DIR / "terminal_pastes.json", list)


def _remove_paste_file(entry: dict) -> None:
    """Best-effort delete of one registry entry's file (host path or container)."""
    path = str(entry.get("path") or "")
    if not os.path.basename(path).startswith("pasted-"):
        return  # safety: never remove anything but server-generated paste names
    container = entry.get("container")
    try:
        if container:
            subprocess.run(
                ["docker", "exec", container, "/bin/sh", "-c", f"rm -f {shlex.quote(path)}"],
                capture_output=True,
                timeout=15.0,
                check=False,
            )
        elif os.path.exists(path):
            os.unlink(path)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Terminal paste cleanup failed for %s: %s", path, exc)


def record_paste(path: str, container: str | None = None) -> None:
    """Add a pasted file to the TTL registry and trim it to _PASTE_REGISTRY_KEEP."""
    store = _pastes_store()

    def _append(data):
        if not isinstance(data, list):
            data[:] = []  # degenerate store — restart the registry
        data.append({"path": path, "created": time.time(), "container": container})
        overflow = []
        if len(data) > _PASTE_REGISTRY_KEEP:
            overflow = data[:-_PASTE_REGISTRY_KEEP]
            del data[:-_PASTE_REGISTRY_KEEP]
        return overflow

    # File removal happens *after* the store update — never hold the lock over
    # docker/subprocess I/O. Oldest first: they are the closest to TTL anyway.
    for entry in store.update(_append):
        _remove_paste_file(entry)


def sweep_pastes(now: float | None = None) -> int:
    """Delete pasted-* files older than the TTL; returns how many were removed."""
    global _last_paste_sweep
    now = now if now is not None else time.time()
    _last_paste_sweep = now
    store = _pastes_store()

    def _sweep(data):
        if not isinstance(data, list):
            return []
        keep: list = []
        removed: list = []
        for entry in data:
            try:
                age = now - float(entry.get("created") or 0)
            except (TypeError, ValueError):
                age = _PASTE_TTL_S + 1  # corrupt row — drop it
            if age <= _PASTE_TTL_S and isinstance(entry, dict):
                keep.append(entry)
            else:
                removed.append(entry)
        data[:] = keep
        return removed

    # Delete files after the store update — never hold the lock over I/O.
    removed = store.update(_sweep)
    for entry in removed:
        _remove_paste_file(entry)
    if removed:
        logger.info(
            "Terminal paste cleanup: removed %d pasted-* file(s) older than %d h",
            len(removed),
            _PASTE_TTL_S // 3600,
        )
    return len(removed)


def _maybe_sweep_pastes() -> None:
    """Lazy periodic sweep between successful pastes (the startup sweep is in main.py)."""
    if time.time() - _last_paste_sweep < _PASTE_SWEEP_INTERVAL_S:
        return
    try:
        sweep_pastes()
    except Exception:
        logger.error("Terminal paste sweep failed", exc_info=True)


@router.websocket("/ws/terminal/{target}")
async def ws_terminal(websocket: WebSocket, target: str) -> None:
    """Provide an interactive PTY session over WebSocket.

    Args:
        websocket: The incoming WebSocket connection.
        target: Session target — host | sudo | user:<name> | container:<name>
                | agent:<name>. Every target is admin-only.
    """

    token = websocket.query_params.get("token", "")
    if not token:
        # Cookie fallback — the named session cookie set by POST /api/auth/login
        # (audit S9), same as `_get_token` in backend/main.py, so a browser
        # session works without the JWT landing in access logs.
        token = (websocket.cookies.get("ethos_token") or "").strip()
    from backend.routers.auth import _verify_token

    payload = _verify_token(token)
    if not payload:
        await websocket.accept()
        logger.warning("Terminal WebSocket rejected: missing or invalid token")
        await websocket.close(code=4001, reason="Authentication required")
        return
    username = payload.get("username", "?")

    # Every target is admin-only: a shell on the host, as another user, inside
    # a container or in an agent CLI all bypass path_scope and file permissions.
    if str(payload.get("role") or "user") != "admin":
        logger.warning("Terminal target %r denied for non-admin user %s", target, username)
        await websocket.accept()
        await websocket.close(code=4003, reason="Admin access required")
        return

    global _active_sessions
    if _active_sessions >= MAX_SESSIONS:
        logger.warning("Terminal session rejected for %s: %d sessions already active", username, _active_sessions)
        await websocket.accept()
        await websocket.close(code=1013, reason="Too many terminal sessions; try again later")
        return
    if _user_sessions.get(username, 0) >= MAX_SESSIONS_PER_USER:
        logger.warning(
            "Terminal session rejected for %s: %d sessions already active for this user",
            username,
            _user_sessions.get(username, 0),
        )
        await websocket.accept()
        await websocket.close(code=1013, reason="Too many terminal sessions for this user")
        return

    await websocket.accept()
    _active_sessions += 1
    _user_sessions[username] = _user_sessions.get(username, 0) + 1

    loop = asyncio.get_running_loop()
    started_at = loop.time()
    proc: subprocess.Popen | None = None
    master_fd: int | None = None
    reader_installed = False
    writer_active = [False]  # True while loop.add_writer waits for PTY writability
    pump_task: asyncio.Task | None = None
    finalize_task: asyncio.Task | None = None
    idle_task: asyncio.Task | None = None
    idle_stop = asyncio.Event()

    try:
        if pty is None:
            logger.error("Terminal requested but PTY support is unavailable on this platform")
            await websocket.send_text("[Error: PTY not supported on this platform]")
            await websocket.close(code=1011)
            return

        if not _validate_target(target):
            reason = ""
            if target.startswith("user:"):
                _ok, reason = _check_user_target(target.split(":", 1)[1])
            logger.warning(
                "Rejected invalid terminal target %r from user %s%s", target, username, f" ({reason})" if reason else ""
            )
            await websocket.send_text(f"[Error: {reason or 'invalid terminal target'}]")
            await websocket.close(code=4002)
            return

        resolved_cwd = None
        cwd_param = websocket.query_params.get("cwd", "")
        if cwd_param:
            if target.startswith("container:"):
                logger.debug("Ignoring cwd %r for container target %s", cwd_param, target)
            else:
                resolved_cwd = _validate_cwd(cwd_param)
                if resolved_cwd is None:
                    logger.warning("Rejected terminal session for %s: invalid cwd %r", username, cwd_param)
                    await websocket.send_text(f"[Error: invalid working directory {cwd_param!r}]")
                    await websocket.close(code=4004, reason="Invalid working directory")
                    return

        try:
            argv, tmux_session = _build_session_cmd(
                target, username, websocket.query_params.get("sid", ""), resolved_cwd
            )
        except ValueError as exc:
            logger.warning("Terminal target %r rejected for %s: %s", target, username, exc)
            await websocket.send_text(f"[Error: {exc}]")
            await websocket.close(code=4002, reason="Invalid target")
            return

        if tmux_session:
            # Best-effort cleanup of stale sessions from previous server runs.
            try:
                await asyncio.to_thread(_reap_tmux_sessions)
            except Exception as exc:  # reaper must never block a session start
                logger.warning("tmux reaper failed: %s", exc)

        master_fd, slave_fd = pty.openpty()
        # Narrowed alias: `master_fd` is `int | None` for the finally-block,
        # but from here on the fd is always valid (the Popen failure path
        # closes it and returns before the pump below is installed).
        fd = master_fd

        # Non-blocking master: a paste larger than the tty input buffer would
        # otherwise block this write and freeze the whole event loop. Input is
        # pumped in PTY_WRITE_CHUNK pieces with add_writer backpressure below.
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)

        with contextlib.suppress(OSError):
            _apply_resize(fd, 80, 24)

        env = _build_env(target, username)
        child: subprocess.Popen
        try:
            child = subprocess.Popen(
                argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
                preexec_fn=_pty_preexec,
                env=env,
                cwd=resolved_cwd,
            )
        except Exception as exc:
            logger.error("Failed to start terminal process for %s (user=%s): %s", target, username, exc)
            os.close(fd)
            master_fd = None
            await websocket.send_text(f"[Error: could not start shell: {exc}]")
            await websocket.close(code=1011)
            return
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        proc = child

        if tmux_session:
            # tmux drops in-pane OSC 52 unless set-clipboard is on — without
            # this the browser clipboard tap never sees copied selections.
            # Runs AFTER new-session so the server socket exists; the helper
            # retries briefly while it binds.
            try:
                await asyncio.to_thread(_ensure_tmux_clipboard)
            except Exception as exc:  # must never block a session start
                logger.warning("tmux clipboard option failed: %s", exc)

        logger.info(
            "Terminal session started: target=%s user=%s pid=%d cwd=%s tmux=%s",
            target,
            username,
            child.pid,
            resolved_cwd,
            tmux_session or "-",
        )

        # #740 — inject tmux pane history on attach to restore scrollback
        if tmux_session:
            await _send_tmux_capture(websocket, tmux_session)

        # ── PTY output pump: loop.add_reader keeps this thread-free (the old
        # run_in_executor(None, os.read, …) blocked default-pool threads, one
        # per session, starving every other asyncio.to_thread caller). ──
        out_buf = bytearray()
        eof = loop.create_future()
        reader_paused = [False]  # mutable cell shared by the closures below

        def _pause_reader() -> None:
            if not reader_paused[0]:
                reader_paused[0] = True
                with contextlib.suppress(Exception):
                    loop.remove_reader(fd)

        def _resume_reader() -> None:
            if reader_paused[0]:
                reader_paused[0] = False
                loop.add_reader(fd, _on_readable)

        async def _drain() -> None:
            while out_buf:
                take = bytes(out_buf[:PTY_READ_CHUNK])
                del out_buf[: len(take)]
                try:
                    await websocket.send_bytes(take)
                except Exception:
                    # Client gone — stop reading the PTY so out_buf cannot grow
                    # without bound; _finalize still reports the exit.
                    _pause_reader()
                    return
                if reader_paused[0] and len(out_buf) <= PTY_BUF_LOW_S:
                    _resume_reader()

        def _on_readable() -> None:
            nonlocal pump_task
            try:
                chunk = os.read(fd, PTY_READ_CHUNK)
            except BlockingIOError:
                return  # non-blocking fd, nothing readable right now
            except OSError:
                chunk = b""
            if chunk:
                out_buf.extend(chunk)
                if len(out_buf) > PTY_BUF_HIGH_S and not reader_paused[0]:
                    # Slow/stalled client: stop reading until the drain catches up.
                    _pause_reader()
                if pump_task is None or pump_task.done():
                    pump_task = loop.create_task(_drain())
            elif not eof.done():
                eof.set_result(None)

        async def _finalize() -> None:
            """Wait for PTY EOF, reap the process and tell the client."""
            await eof
            code = -1
            child = proc
            if child is not None:

                def _reap() -> int | None:
                    try:
                        return child.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        return None

                code = await loop.run_in_executor(None, _reap)
                if code is None:
                    code = child.returncode if child.returncode is not None else -1
            logger.info("Terminal shell exited: target=%s user=%s code=%s", target, username, code)
            try:
                await websocket.send_text(f"\r\n\x1b[90m[shell exited with code {code}]\x1b[0m\r\n")
                await websocket.close(code=1000, reason="shell exited")
            except Exception as exc:
                logger.debug("Could not send shell-exit notice for %s (client likely gone): %s", target, exc)

        # ── Input buffer: WebSocket → PTY master, chunked with backpressure ──
        in_buf = bytearray()

        def _pump_input() -> None:
            """Drain `in_buf` into the PTY master without ever blocking.

            A large clipboard paste arrives as a single WebSocket message far
            beyond the tty's ~4 KiB input buffer. Writing in small chunks on a
            non-blocking fd and waiting for writability (``add_writer``) lets
            the shell drain at its own pace; the event loop keeps serving.
            """
            while in_buf:
                take = bytes(in_buf[:PTY_WRITE_CHUNK])
                try:
                    written = os.write(fd, take)
                except BlockingIOError:
                    if not writer_active[0]:
                        loop.add_writer(fd, _pump_input)
                        writer_active[0] = True
                    return
                except OSError as exc:
                    logger.warning("PTY write failed for %s: %s", target, exc)
                    in_buf.clear()
                    return
                del in_buf[:written]
            if writer_active[0]:
                with contextlib.suppress(Exception):
                    loop.remove_writer(fd)
                writer_active[0] = False

        def _enqueue_input(data: bytes) -> None:
            if len(in_buf) + len(data) > PTY_BUF_HIGH_S:
                logger.warning("Terminal input buffer overflow for %s — dropping input", target)
                return
            in_buf.extend(data)
            _pump_input()

        loop.add_reader(fd, _on_readable)
        reader_installed = True
        finalize_task = loop.create_task(_finalize())

        # ── Idle watchdog: close after IDLE_TIMEOUT_S without client input.
        # With tmux persistence the work itself survives this. ──
        last_activity = [loop.time()]

        async def _idle_watchdog() -> None:
            while not idle_stop.is_set():
                timed_out = False
                try:
                    await asyncio.wait_for(idle_stop.wait(), timeout=IDLE_CHECK_INTERVAL_S)
                except asyncio.TimeoutError:
                    timed_out = True  # check interval elapsed — evaluate below
                if timed_out and loop.time() - last_activity[0] >= IDLE_TIMEOUT_S:
                    logger.info(
                        "Terminal session idle over %d h — closing: target=%s user=%s",
                        IDLE_TIMEOUT_S // 3600,
                        target,
                        username,
                    )
                    try:
                        await websocket.send_text(
                            f"\r\n\x1b[90m[idle timeout — closing after "
                            f"{IDLE_TIMEOUT_S // 3600} h without input]\x1b[0m\r\n"
                        )
                        await websocket.close(code=4000, reason="idle timeout")
                    except Exception as exc:
                        logger.debug("Idle-timeout notice not delivered (client likely gone): %s", exc)
                    return

        idle_task = loop.create_task(_idle_watchdog())

        # ── Input pump: WebSocket → PTY ──
        while True:
            msg = await websocket.receive()

            if msg.get("type") == "websocket.disconnect":
                break
            last_activity[0] = loop.time()
            if "bytes" in msg:
                data = msg["bytes"]
            elif "text" in msg:
                size, is_control = _read_resize(msg["text"])
                if is_control:
                    if size is not None:
                        try:
                            _apply_resize(fd, *size)
                        except OSError as exc:
                            logger.warning("Resize failed for %s: %s", target, exc)
                    continue
                data = msg["text"].encode()
            else:
                continue

            _enqueue_input(data)
    except WebSocketDisconnect:
        logger.info("Terminal WebSocket disconnected: %s", target)
    finally:
        idle_stop.set()
        for task in (idle_task, finalize_task, pump_task):
            if task is not None and not task.done():
                task.cancel()
        if master_fd is not None and writer_active[0]:
            with contextlib.suppress(Exception):
                loop.remove_writer(master_fd)
        if master_fd is not None:
            if reader_installed:
                with contextlib.suppress(Exception):
                    loop.remove_reader(master_fd)
            with contextlib.suppress(OSError):
                os.close(master_fd)
        if proc is not None:
            _terminate_session(proc)
        _active_sessions -= 1
        remaining = _user_sessions.get(username, 0) - 1
        if remaining > 0:
            _user_sessions[username] = remaining
        else:
            _user_sessions.pop(username, None)
        logger.info("Terminal session ended: target=%s user=%s after %.1fs", target, username, loop.time() - started_at)
