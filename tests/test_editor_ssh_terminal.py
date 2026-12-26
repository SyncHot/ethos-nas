#!/usr/bin/env python3
"""Tests — Editor SSH terminal WebSocket proxy (/ws/terminal-ssh/{host_id}, #314).

Part A (unit, no server): `prepare_terminal_session` argv/env construction —
`ssh -tt` as an argument list (never shell=True), secrets never in argv, temp
key file lifecycle, sshpass env for password auth — plus the session-cap
decision function.

Part B (WS/API, needs a running instance): JWT enforcement (4001), saved-hosts
allowlist (4002 for unknown hosts), spawn + EOF cleanup against an unreachable
host, per-user capacity (1013) with a held-open loopback listener, counter
release after disconnect, and — when a real SSH server answers on loopback —
a full type/echo round-trip on the remote host.

Run:  .venv/bin/python run_tests.py --filter editor_ssh_terminal
      ETHOS_TEST_BASE=http://127.0.0.1:9001 to target a non-default port.
"""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
if urllib.parse.urlparse(BASE).scheme not in ("http", "https"):
    raise SystemExit(f"ETHOS_TEST_BASE must be http(s), got {BASE!r}")
WS_BASE = BASE.replace("https://", "wss://").replace("http://", "ws://")
USER = os.environ.get("ETHOS_TEST_USER", "marcin")
PASS = os.environ.get("ETHOS_TEST_PASS") or os.environ.get("ETHOS_TEST_PASSWORD") or ""

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


# ── Part A: unit tests against the service + cap logic (temp DATA_DIR) ──────

_DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-edssh-term-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(_DATA_DIR)

from backend.services import editor_ssh_service as svc  # noqa: E402
from backend.routers import editor_ssh_terminal as rt  # noqa: E402

FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nunit-test-key\n-----END OPENSSH PRIVATE KEY-----\n"
FAKE_PW = "S3cr…w!"


def unit_tests() -> None:
    print("Part A — service unit tests (no network)")

    # key auth: ssh -tt argument list, temp key file, secret never in argv
    rec = {"_port": 2222, "_user": "dev", "_hostname": "box.example", "_secret": FAKE_KEY, "_auth_type": "key"}
    argv, env, cleanup = svc.prepare_terminal_session(rec)
    check("key auth: argv is ssh -tt argument list", argv[:2] == ["ssh", "-tt"], str(argv[:3]))
    check("key auth: port + target passed as args", "-p" in argv and "2222" in argv and argv[-1] == "dev@box.example")
    check("key auth: no command after target (interactive shell)", argv[-1].count("@") == 1 and "-i" in argv)
    check("key auth: secret never in argv", all(FAKE_KEY not in a for a in argv))
    key_arg = argv[argv.index("-i") + 1] if "-i" in argv else ""
    check(
        "key auth: temp key file exists, 0600",
        bool(key_arg) and os.path.exists(key_arg) and oct(os.stat(key_arg).st_mode)[-3:] == "600",
    )
    check("key auth: BatchMode kept for key auth", "BatchMode=yes" in argv)
    cleanup()
    check("key auth: cleanup removes temp key file", not os.path.exists(key_arg))

    # password auth: sshpass -e + SSHPASS env, secret never in argv, no BatchMode
    rec_pw = {"_port": 22, "_user": "dev", "_hostname": "box.example", "_secret": FAKE_PW, "_auth_type": "password"}
    orig_which = shutil.which
    try:
        shutil.which = lambda name: "/usr/bin/sshpass"
        argv_pw, env_pw, cleanup_pw = svc.prepare_terminal_session(rec_pw)
        check("password auth: sshpass -e prefix", argv_pw[:2] == ["sshpass", "-e"], str(argv_pw[:3]))
        check("password auth: SSHPASS env carries the secret", env_pw.get("SSHPASS") == FAKE_PW)
        check("password auth: secret never in argv", all(FAKE_PW not in a for a in argv_pw))
        check("password auth: no BatchMode (sshpass needs the prompt)", "BatchMode=yes" not in argv_pw)
        check("password auth: target still user@host", argv_pw[-1] == "dev@box.example")
        if cleanup_pw is not None:
            cleanup_pw()  # password auth has no temp file — must not raise
    finally:
        shutil.which = orig_which

    # password auth without sshpass → readable SshError (never a silent fallback)
    try:
        shutil.which = lambda name: None
        svc.prepare_terminal_session(rec_pw)
        check("password without sshpass → SshError", False)
    except svc.SshError as exc:
        check("password without sshpass → SshError", "sshpass" in str(exc))
    finally:
        shutil.which = orig_which

    # session-cap decision (the 1013 gate) — pure function, no sockets needed
    rt._active_sessions = 0
    rt._user_sessions.clear()
    check("cap: fresh user allowed", rt._capacity_error("alice") is False)
    rt._user_sessions["alice"] = rt.MAX_SSH_SESSIONS_PER_USER
    check("cap: per-user limit rejects", rt._capacity_error("alice") is True)
    check("cap: other user still allowed under per-user limit", rt._capacity_error("bob") is False)
    rt._active_sessions = rt.MAX_SSH_SESSIONS
    check("cap: global limit rejects everyone", rt._capacity_error("bob") is True)
    rt._active_sessions = 0
    rt._user_sessions.clear()


# ── Part B: WS/API tests against a running instance ─────────────────────────


def api(method: str, path: str, token: str | None = None, body: dict | None = None) -> tuple[int, dict | None]:
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)  # nosec B310 — scheme-guarded at import
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            parsed = json.loads(raw)
            return e.code, parsed if isinstance(parsed, dict) else {"_raw": str(parsed)}
        except Exception:
            return e.code, {"_raw": raw}


def login() -> str:
    code, data = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if code != 200 or not isinstance(data, dict):
        check("login", False, f"HTTP {code}")
        return ""
    return data["token"]


# ── Real-SSH fixture: ephemeral key-auth host on the loopback sshd ──────────
#
# The capacity and round-trip checks need sessions that stay open. On the QA VM
# the server runs in the guest while tests run on the host, so host-side
# loopback listeners are unreachable from it; the guest's own sshd (:22) is the
# deterministic target instead. We add an ephemeral public key to the guest's
# authorized_keys (marked line, removed on teardown) and point a saved host at
# 127.0.0.1:22 with key auth. Everything degrades to SKIP when unavailable —
# these checks never fail because a fixture is missing.

_GUEST_MARKER = "ethos-test-314"


def _guest_ssh_env():
    host = os.environ.get("ETHOS_TEST_SSH_HOST", "").strip()
    if not host:
        return None
    port = os.environ.get("ETHOS_TEST_SSH_PORT", "").strip() or "18191"
    user = os.environ.get("ETHOS_TEST_USER", "qa").strip() or "qa"
    key = os.environ.get("ETHOS_TEST_SSH_KEY", "").strip() or str(Path.home() / ".ssh" / "ethos-qa")
    return host, port, user, key


def _guest_ssh(remote_cmd: str, timeout: int = 30):
    """Run one command in the QA guest over SSH (key auth). None on failure."""
    env = _guest_ssh_env()
    if not env:
        return None
    host, port, user, key = env
    cmd = [
        "ssh",
        "-i",
        key,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-p",
        port,
        f"{user}@{host}",
        remote_cmd,
    ]  # nosec B603 — fixed argv list, no shell on this side
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)  # nosec B603
        return proc if proc.returncode == 0 else None
    except Exception:
        return None


def _setup_real_ssh_host(token: str):
    """Create a key-auth saved host pointing at the loopback sshd.

    Returns (host_id, key_dir) or (None, None). Adds the ephemeral public key
    to the guest's authorized_keys under a marker comment; the caller must run
    _teardown_real_ssh_host afterwards.
    """
    if not _guest_ssh_env():
        return None, None
    key_dir = tempfile.mkdtemp(prefix="ethos-edssh-key-")
    try:
        gen = subprocess.run(  # nosec B603 — fixed argv
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", f"{key_dir}/id_ed25519", "-C", _GUEST_MARKER],
            capture_output=True,
            timeout=30,
        )  # nosec B603
        if gen.returncode != 0:
            return None, None
        pub = Path(f"{key_dir}/id_ed25519.pub").read_text().strip()
        priv = Path(f"{key_dir}/id_ed25519").read_text()
        line = shlex.quote(f"{pub} {_GUEST_MARKER}")
        r = _guest_ssh(
            f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            f"grep -qF {_GUEST_MARKER!r} ~/.ssh/authorized_keys 2>/dev/null || "
            f"echo {line} >> ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys"
        )
        if r is None:
            return None, None
        code, rec = api(
            "POST",
            "/api/editor/ssh/hosts",
            token,
            _host_payload(
                name="ws-real-key", hostname="127.0.0.1", port=22, user=USER, auth_type="key", private_key=priv
            ),
        )
        host_id = (rec or {}).get("id", "")
        if not host_id:
            return None, None
        code, body = api("POST", f"/api/editor/ssh/hosts/{host_id}/test", token)
        if code != 200 or not (body or {}).get("ok"):
            api("DELETE", f"/api/editor/ssh/hosts/{host_id}", token)
            return None, None
        return host_id, key_dir
    except Exception:
        return None, None


def _teardown_real_ssh_host(token: str, host_id, key_dir) -> None:
    if host_id:
        api("DELETE", f"/api/editor/ssh/hosts/{host_id}", token)
    if _guest_ssh_env():
        _guest_ssh(f"sed -i '/{_GUEST_MARKER}/d' ~/.ssh/authorized_keys 2>/dev/null; true")
    if key_dir:
        shutil.rmtree(key_dir, ignore_errors=True)


def _host_payload(**over) -> dict:
    base = {
        "name": "ws-test-host",
        "hostname": "127.0.0.1",
        "port": 1,
        "user": "nobody",
        "auth_type": "key",
        "private_key": FAKE_KEY,
    }
    base.update(over)
    return base


async def _close_code(ws, timeout: float = 20.0):
    """Drain messages until the close frame; return (close_code|None, text)."""
    from websockets.exceptions import ConnectionClosed

    text = ""
    try:
        while True:
            msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
            if isinstance(msg, str):
                text += msg
    except ConnectionClosed as exc:
        return (exc.rcvd.code if exc.rcvd is not None else None), text
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001 — transport hiccup
        return None, text
    return None, text


async def ws_tests() -> None:
    print("Part B — WebSocket tests against running instance")
    if not PASS:
        print("  [SKIP] ETHOS_TEST_PASSWORD not set")
        return
    from websockets.asyncio.client import connect

    token = login()
    if not token:
        print("  [SKIP] remaining checks need a successful login")
        return

    # 1) missing / garbage token → 4001
    for label, qs in [("missing JWT", ""), ("garbage JWT", "?token=not.a.jwt")]:
        try:
            async with connect(f"{WS_BASE}/ws/terminal-ssh/deadbeef{qs}") as ws:
                code, _ = await _close_code(ws)
        except Exception as exc:  # refused before a close frame also counts as reject
            code = 4001 if "4001" in str(exc) else None
        check(f"rejects {label} (close 4001)", code == 4001, f"code={code}")

    # 2) unknown host → 4002 with one identical message (no enumeration oracle)
    async with connect(f"{WS_BASE}/ws/terminal-ssh/deadbeef?token={token}") as ws:
        code, text = await _close_code(ws)
    check("unknown host → close 4002", code == 4002, f"code={code}")
    check("unknown host message is generic", "not found or not accessible" in text, text[:80])

    # 3) real (unreachable) host record → spawn happens, ssh exits fast, the
    #    client gets the exit notice (spawn/EOF/cleanup path, no hang).
    code, rec = api("POST", "/api/editor/ssh/hosts", token, _host_payload(name="ws-unreachable"))
    host_id = (rec or {}).get("id", "")
    check("setup: unreachable host created", code == 201 and bool(host_id), f"HTTP {code}")
    if host_id:
        async with connect(f"{WS_BASE}/ws/terminal-ssh/{host_id}?token={token}") as ws:
            _, text = await _close_code(ws, timeout=30)
        check("unreachable host: exit notice delivered", "ssh session ended" in text, text[:80])
        api("DELETE", f"/api/editor/ssh/hosts/{host_id}", token)

    # 4) Real-SSH fixture: ephemeral key-auth host on the loopback sshd.
    #    Used by the capacity check below (real held sessions) and by the
    #    type/echo round-trip. Skipped — never failed — when unavailable.
    real_host, key_dir = _setup_real_ssh_host(token)
    if not real_host:
        print("  [SKIP] no key-auth sshd reachable for capacity/round-trip e2e — unit checks above cover the cap logic")

    # 5) capacity: open MAX+1 sessions against the real host; idle remote
    #    shells keep them open, so the extra one must be closed with 1013.
    if real_host:
        sessions = []
        rejected_1013 = 0
        stayed_open = 0
        closed_early = 0
        try:
            for _ in range(rt.MAX_SSH_SESSIONS_PER_USER + 1):
                sessions.append(await connect(f"{WS_BASE}/ws/terminal-ssh/{real_host}?token={token}"))
            await asyncio.sleep(2.0)  # let every handler spawn + increment
            for ws in sessions:
                try:
                    await asyncio.wait_for(ws.recv(), timeout=0.3)
                    stayed_open += 1  # a message arrived — still open
                except Exception as exc:
                    from websockets.exceptions import ConnectionClosed

                    if isinstance(exc, ConnectionClosed) and exc.rcvd is not None:
                        if exc.rcvd.code == 1013:
                            rejected_1013 += 1
                        else:
                            closed_early += 1
                    else:
                        stayed_open += 1  # recv timeout — still open
            check(
                f"capacity: exactly one of {rt.MAX_SSH_SESSIONS_PER_USER + 1} rejected (1013)",
                rejected_1013 == 1 and stayed_open == rt.MAX_SSH_SESSIONS_PER_USER and closed_early == 0,
                f"rejected={rejected_1013} open={stayed_open} closed_early={closed_early}",
            )
        finally:
            for ws in sessions:
                try:
                    await ws.close()
                except Exception:
                    pass  # already closed by the server — fine
            await asyncio.sleep(0.5)

        # 6) counter release: after closing everything, a fresh connection
        #    reaches the allowlist stage again (4002, not 1013).
        async with connect(f"{WS_BASE}/ws/terminal-ssh/deadbeef?token={token}") as ws:
            code, _ = await _close_code(ws, timeout=10)
        check("capacity: sessions released after disconnect", code == 4002, f"code={code}")

        # 7) real round-trip: type an echo command on the remote host and read
        #    the output back. The typed text is quote-split (MAR''KER) so the
        #    PTY's input echo can never masquerade as the command's output.
        typed_cmd = f"ETHOS_SSH_WS_MAR''KER_{os.getpid()}"
        want = f"ETHOS_SSH_WS_MARKER_{os.getpid()}"
        saw_marker = False
        shell_output = ""
        try:
            async with connect(f"{WS_BASE}/ws/terminal-ssh/{real_host}?token={token}") as ws:
                deadline = time.time() + 30
                typed = False
                while time.time() < deadline and not saw_marker:
                    if not typed and (shell_output or time.time() > deadline - 25):
                        # Shell is up (banner/prompt seen) — or give it a moment
                        # and type anyway; a silent shell still answers echo.
                        await ws.send(f"echo {typed_cmd}\r")
                        typed = True
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=min(2.0, max(0.5, deadline - time.time())))
                    except asyncio.TimeoutError:
                        continue
                    text = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    shell_output += text
                    if want in shell_output:
                        saw_marker = True
        except Exception as exc:
            print(f"  [INFO] round-trip connection ended: {type(exc).__name__}")
        check(
            "real sshd: typed echo comes back from the remote host",
            saw_marker,
            "" if saw_marker else f"output tail: {shell_output[-120:]!r}",
        )

    _teardown_real_ssh_host(token, real_host, key_dir)


def main() -> int:
    try:
        unit_tests()
        asyncio.run(ws_tests())
    finally:
        shutil.rmtree(_DATA_DIR, ignore_errors=True)
    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
