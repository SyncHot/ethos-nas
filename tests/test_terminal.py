#!/usr/bin/env python3
"""EthOS NAS — Terminal router unit tests (no server needed).

Covers the pure helpers of backend/routers/terminal.py: target command
building (incl. the tmux persistence wrapper and the container sh fallback),
the minimal-environment builder (server secrets must never leak into shells),
sid validation, resize/ping frame classification and the admin guard wiring on
GET /api/terminal/options.

Run standalone:  .venv/bin/python tests/test_terminal.py
Or via the suite: ETHOS_TEST_PASSWORD=*** .venv/bin/python run_tests.py --filter terminal
"""

import asyncio
import os
import re
import shlex
import sys
import tempfile

# Isolate any DATA_DIR side effects before backend.config is imported.
os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-term-test-"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.routers import terminal as term  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"[PASS] {name}")
    else:
        _FAIL += 1
        print(f"[FAIL] {name}{(' — ' + detail) if detail else ''}")


def _with_tmux(monkey_value):
    """Temporarily override the tmux probe."""
    original = term._tmux_path
    term._tmux_path = lambda: monkey_value
    return original


def _with_tmux_socket(monkey_value):
    """Temporarily point settings.TMUX_SOCKET somewhere; returns a restore fn.

    The router prefers the dedicated ethos-terminal.service socket whenever its
    path (or directory) exists on the host, so every tmux test pins this setting
    — assertions must not depend on whether that unit happens to be installed.
    """
    from backend.config import settings

    original = settings.TMUX_SOCKET
    settings.TMUX_SOCKET = monkey_value

    def _restore():
        settings.TMUX_SOCKET = original

    return _restore


def test_build_cmd() -> None:
    check("host target", term._build_cmd("host") == ["/bin/bash", "--login"])
    check("sudo target", term._build_cmd("sudo") == ["sudo", "/bin/bash", "--login"])
    check("user target", term._build_cmd("user:alice") == ["su", "-", "alice"])
    login_cmd = term._build_cmd("login")
    check(
        "login target is an in-PTY login prompt",
        login_cmd[:4] == ["/bin/bash", "--noprofile", "--norc", "-c"]
        and "printf 'login: '" in login_cmd[4]
        and 'su - "$__u"' in login_cmd[4]
        and term._validate_target("login"),
        detail=str(login_cmd),
    )

    ccmd = term._build_cmd("container:web")
    check(
        "container uses sh wrapper (bash fallback)",
        ccmd[:4] == ["docker", "exec", "-it", "web"] and ccmd[4] == "/bin/sh" and "exec /bin/bash" in ccmd[-1],
        detail=str(ccmd),
    )

    unknown_ok = True
    try:
        term._build_cmd("agent:definitely-not-installed-xyz")
        unknown_ok = False
    except ValueError:
        pass
    check("unknown agent raises ValueError", unknown_ok)


def test_session_cmd_tmux() -> None:
    # Pin the EthOS terminal socket to an absent path so these assertions
    # describe the default-socket fallback on every host (see _tmux_prefix).
    restore_sock = _with_tmux_socket(os.path.join(tempfile.mkdtemp(prefix="ethos-term-nosock-"), "absent", "tmux.sock"))
    original = _with_tmux("/usr/bin/tmux")
    try:
        argv, session = term._build_session_cmd("host", "marcin", "abc12345-6789-abcd-ef01-23456789abcd", "/tmp")
        check("tmux session name", session == "et-abc12345-6789-abcd-ef01-23456789abcd", detail=str(session))
        check("tmux new-session -A", argv[:4] == ["/usr/bin/tmux", "new-session", "-A", "-s"], detail=str(argv))
        check("tmux cwd flag", "-c" in argv and "/tmp" in argv, detail=str(argv))
        # The command must survive shell round-trip as exactly one quoted arg.
        payload = argv[-1]
        check("command is a single shlex-joined arg", shlex.split(payload) == ["/bin/bash", "--login"], detail=payload)

        # Containers ignore cwd (docker exec has no meaningful -c here).
        argv2, _s2 = term._build_session_cmd("container:web", "marcin", "abc12345-6789-abcd-ef01-23456789abcd", "/tmp")
        check("container target ignores cwd in tmux wrapper", "-c" not in argv2, detail=str(argv2))

        # Invalid sid → ephemeral fallback (no tmux).
        argv3, session3 = term._build_session_cmd("host", "marcin", "../etc/passwd", None)
        check(
            "invalid sid falls back to ephemeral",
            session3 is None and argv3 == ["/bin/bash", "--login"],
            detail=str((argv3, session3)),
        )

        # Missing sid → ephemeral fallback.
        argv4, session4 = term._build_session_cmd("host", "marcin", "", None)
        check("missing sid falls back to ephemeral", session4 is None, detail=str(session4))
    finally:
        term._tmux_path = original
        restore_sock()

    # No tmux installed → always ephemeral, even with a valid sid.
    original = _with_tmux(None)
    try:
        argv, session = term._build_session_cmd("host", "marcin", "abc12345-6789-abcd-ef01-23456789abcd", None)
        check("no tmux → ephemeral", session is None and argv == ["/bin/bash", "--login"])
    finally:
        term._tmux_path = original
        restore_sock()


def test_tmux_prefix() -> None:
    """The router talks to the dedicated ethos-terminal.service socket when present.

    That tmux server lives in its own systemd cgroup, so et-* sessions survive
    ethos-nas restarts (the NAS unit's KillMode=mixed would otherwise SIGKILL a
    backend-spawned server). Without the unit the default tmux socket is used —
    exactly the pre-unit behaviour.
    """
    from backend.config import settings

    # No tmux at all → no prefix; callers fall back to ephemeral PTYs.
    restore = _with_tmux(None)
    check("no tmux → empty prefix", term._tmux_prefix() == [])
    term._tmux_path = restore

    with tempfile.TemporaryDirectory(prefix="ethos-term-prefix-") as d:
        restore_sock = _with_tmux_socket(os.path.join(d, "no-such-dir", "tmux.sock"))
        original = _with_tmux("/usr/bin/tmux")
        try:
            check("unit absent → default tmux socket", term._tmux_prefix() == ["/usr/bin/tmux"])

            # Socket file present (dedicated server running) → use it.
            sock = os.path.join(d, "tmux.sock")
            open(sock, "w").close()
            settings.TMUX_SOCKET = sock
            check("socket present → -S prefix", term._tmux_prefix() == ["/usr/bin/tmux", "-S", sock])

            # The session argv carries the prefix too.
            argv, session = term._build_session_cmd("host", "marcin", "abc12345-6789-abcd-ef01-23456789abcd", None)
            check(
                "session argv uses the dedicated socket",
                argv[:6] == ["/usr/bin/tmux", "-S", sock, "new-session", "-A", "-s"]
                and session == "et-abc12345-6789-abcd-ef01-23456789abcd",
                detail=str(argv),
            )

            # Directory present but socket missing (unit installed, server
            # momentarily restarting) → still the EthOS path; tmux binds it and
            # the unit's watchdog adopts the server.
            with tempfile.TemporaryDirectory(prefix="ethos-term-dir-") as d2:
                settings.TMUX_SOCKET = os.path.join(d2, "tmux.sock")
                check(
                    "unit dir present, server restarting → -S prefix",
                    term._tmux_prefix() == ["/usr/bin/tmux", "-S", settings.TMUX_SOCKET],
                )
        finally:
            term._tmux_path = original
            restore_sock()


def test_build_env() -> None:
    os.environ["ETHOS_TEST_SECRET_LEAK"] = "super-secret-value"
    try:
        env = term._build_env("host", "marcin")
        check("env has no server secrets", "ETHOS_TEST_SECRET_LEAK" not in env)
        check(
            "env keeps PATH/TERM/SHELL",
            all(k in env for k in ("PATH", "TERM", "SHELL")) and env["TERM"] == "xterm-256color",
        )
        check("env sets HOME/USER for service account", "HOME" in env and "USER" in env and "LOGNAME" in env)

        # user: target → HOME points at the target account (if it exists here).
        import pwd

        try:
            entry = pwd.getpwnam("marcin")
        except KeyError:
            entry = None
        if entry is not None:
            env_u = term._build_env("user:marcin", "marcin")
            check(
                "user target HOME is the target user's home",
                env_u.get("HOME") == entry.pw_dir,
                detail=str(env_u.get("HOME")),
            )
    finally:
        os.environ.pop("ETHOS_TEST_SECRET_LEAK", None)


def test_done_marker_injection() -> None:
    """Shell integration for command-finished alerts (docs/terminal-pwa.md).

    Bash imports PROMPT_COMMAND from the environment; the injected printf must
    capture $? directly (a function wrapper would reset it) and emit the OSC
    marker as literal backslash escapes for printf to interpret — never raw ESC.
    """
    pc = term._DONE_MARKER_PROMPT_COMMAND
    check(
        "marker captures $? directly via printf",
        pc.startswith("printf ") and "$?" in pc and "ethos-done" in pc,
        detail=pc,
    )
    check(
        "marker uses literal escapes, not raw control bytes",
        "\\033" in pc and "\\007" in pc and "\x1b" not in pc and "\a" not in pc,
        detail=repr(pc),
    )

    for target in ("host", "sudo", "user:marcin", "container:web", "weird"):
        env = term._build_env(target, "marcin")
        check(
            f"{target} target injects the marker",
            env.get("PROMPT_COMMAND", "") == pc,
            detail=env.get("PROMPT_COMMAND", ""),
        )

    # Agent targets run a CLI directly — no shell, no PROMPT_COMMAND.
    check("agent target gets no shell integration", "PROMPT_COMMAND" not in term._build_env("agent:pi", "marcin"))


def test_read_resize() -> None:
    size, control = term._read_resize('{"type":"resize","cols":120,"rows":40}')
    check("resize parsed", control and size == (120, 40))

    size, control = term._read_resize('{"type":"ping"}')
    check("ping dropped, never typed into PTY", control and size is None)

    size, control = term._read_resize('{"type":"resize","cols":0,"rows":0}')
    check("out-of-range resize dropped", control and size is None)

    size, control = term._read_resize("ls -la\r")
    check("plain text passes through as input", not control and size is None)

    size, control = term._read_resize("[1,2,3]")
    check("non-dict JSON passes through as input", not control and size is None)


def test_reap_candidates() -> None:
    now = 1_000_000
    stale = now - term.TMUX_REAP_AGE_S - 3600  # idle longer than the reap age
    fresh = now - 60  # active a minute ago
    lines = [
        f"et-stale\t{stale}\t0",  # unattached + idle → reap
        f"et-fresh\t{fresh}\t0",  # unattached but recently active → keep
        f"et-busy\t{stale}\t1",  # attached → never reap, however old
        f"other\t{stale}\t0",  # not an EthOS session → keep
        "et-malformed",  # wrong field count → skipped
        f"et-badts\tnotanumber\t0",  # unparsable timestamp → skipped
    ]
    candidates = dict(term._reap_candidates(lines, now))
    check("stale unattached session reaped", "et-stale" in candidates)
    check("recently active session kept", "et-fresh" not in candidates)
    check("attached session never reaped", "et-busy" not in candidates)
    check("foreign session untouched", "other" not in candidates)
    check("malformed lines skipped", len(candidates) == 1, detail=str(candidates))


def test_ensure_tmux_clipboard() -> None:
    """tmux silently drops in-pane OSC 52 unless set-clipboard is on.

    The router must apply `set -s set-clipboard on` on the dedicated socket so
    copied selections reach the browser clipboard tap — and a failure here must
    never break a terminal session start.
    """
    from unittest import mock

    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        return mock.Mock(returncode=0, stderr="")

    with tempfile.TemporaryDirectory(prefix="ethos-term-clip-") as d:
        restore_sock = _with_tmux_socket(os.path.join(d, "tmux.sock"))
        original = _with_tmux("/usr/bin/tmux")
        try:
            open(os.path.join(d, "tmux.sock"), "w").close()
            sock = os.path.join(d, "tmux.sock")
            with mock.patch.object(term.subprocess, "run", fake_run):
                ok = term._ensure_tmux_clipboard()
            check(
                "clipboard option applied on the dedicated socket",
                calls == [["/usr/bin/tmux", "-S", sock, "set", "-s", "set-clipboard", "on"]] and ok is True,
                detail=str(calls),
            )

            calls.clear()
            try:
                with mock.patch.object(term.subprocess, "run", side_effect=OSError("boom")):
                    term._ensure_tmux_clipboard()
                check("OSError swallowed", True)
            except OSError as exc:
                check("OSError swallowed", False, detail=str(exc))

            calls.clear()

            def fail_run(argv, **kw):
                calls.append(list(argv))
                return mock.Mock(returncode=1, stderr="no server")

            try:
                with mock.patch.object(term.subprocess, "run", fail_run):
                    ok = term._ensure_tmux_clipboard(attempts=3, delay=0)
                # Retries while the server binds its socket, then gives up
                # quietly — a session start must never fail over this.
                check(
                    "non-zero rc retried then swallowed",
                    len(calls) == 3 and ok is False,
                    detail=str(calls),
                )
            except Exception as exc:  # noqa: BLE001 — test asserts nothing escapes
                check("non-zero rc retried then swallowed", False, detail=str(exc))
        finally:
            term._tmux_path = original
            restore_sock()

    calls.clear()
    original = _with_tmux(None)
    try:
        with mock.patch.object(term.subprocess, "run", fake_run):
            ok = term._ensure_tmux_clipboard()
        check("no tmux → no invocation", calls == [] and ok is True, detail=str(calls))
    finally:
        term._tmux_path = original


def test_backpressure_marks() -> None:
    check(
        "water marks ordered and sane",
        0 < term.PTY_BUF_LOW_S < term.PTY_BUF_HIGH_S,
        detail=f"low={term.PTY_BUF_LOW_S} high={term.PTY_BUF_HIGH_S}",
    )


def test_options_admin_guard() -> None:
    route = next((r for r in term.router.routes if getattr(r, "path", "") == "/api/terminal/options"), None)
    check("options route exists", route is not None)
    if route is None:
        return
    dependant = getattr(route, "dependant", None)  # APIRoute-only attribute
    deps = [d.call for d in getattr(dependant, "dependencies", [])]
    check("options route guarded by admin dependency", term._admin_only in deps, detail=str(deps))


def test_paste_image_helpers() -> None:
    check(
        "image content types map to extensions",
        term._PASTE_IMAGE_EXTS.get("image/png") == "png"
        and term._PASTE_IMAGE_EXTS.get("image/jpeg") == "jpg"
        and "image/svg+xml" not in term._PASTE_IMAGE_EXTS,
    )

    with tempfile.TemporaryDirectory() as d:
        name = term._unique_paste_name(d, "png")
        check("paste name pattern", re.fullmatch(r"pasted-\d{8}-\d{6}\.png", name) is not None, detail=name)
        path = term._write_paste_image(d, "png", b"abc")
        check(
            "paste write lands in the directory",
            os.path.dirname(path) == d and os.path.exists(path),
            detail=path,
        )
        second = term._unique_paste_name(d, "png")
        check("second paste name never overwrites", second != name and not os.path.exists(os.path.join(d, second)))

    # Pane path lookup is inert without tmux or with a bad sid.
    original = term._tmux_path
    term._tmux_path = lambda: None
    try:
        check("pane path without tmux → None", term._pane_current_path("abcdefgh1234") is None)
    finally:
        term._tmux_path = original
    check("pane path with invalid sid → None", term._pane_current_path("x") is None)


def test_tmux_capture_injection() -> None:
    sent: list[str] = []

    class _WS:
        async def send_text(self, data: str) -> None:
            sent.append(data)

    original = term._capture_tmux_pane
    term._capture_tmux_pane = lambda _session: "$ echo hi\nhi\n"
    try:
        asyncio.run(term._send_tmux_capture(_WS(), "ethos-test"))
    finally:
        term._capture_tmux_pane = original
    check("tmux capture history is awaited onto the websocket", sent == ["$ echo hi\nhi\n"], detail=str(sent))


def test_paste_image_route_guard() -> None:
    route = next((r for r in term.router.routes if getattr(r, "path", "") == "/api/terminal/paste-image"), None)
    check("paste-image route exists", route is not None)
    if route is None:
        return
    dependant = getattr(route, "dependant", None)
    deps = [d.call for d in getattr(dependant, "dependencies", [])]
    check("paste-image guarded by admin dependency", term._admin_only in deps, detail=str(deps))


def main() -> int:
    test_build_cmd()
    test_session_cmd_tmux()
    test_tmux_prefix()
    test_build_env()
    test_done_marker_injection()
    test_read_resize()
    test_reap_candidates()
    test_ensure_tmux_clipboard()
    test_backpressure_marks()
    test_options_admin_guard()
    test_paste_image_helpers()
    test_tmux_capture_injection()
    test_paste_image_route_guard()
    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
