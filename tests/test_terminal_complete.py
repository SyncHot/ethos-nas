#!/usr/bin/env python3
"""EthOS NAS — Terminal completion + history API tests (issue #134).

Covers the pure completion helpers and the two admin-only endpoints that feed
the /terminal PWA suggestion strip (`docs/terminal-pwa.md`):

- path completions relative to the session cwd (tmux pane path / account home),
  directories with a trailing `/`, hidden entries only when asked for,
- command completions from $PATH plus shell builtins,
- per-user command history in `terminal_history.json` (capped, deduped),
- auth: 401 without a token, 403 for non-admins, 400 for invalid targets.

Run standalone:  .venv/bin/python tests/test_terminal_complete.py
Or via the suite: ETHOS_TEST_PASSWORD=*** .venv/bin/python run_tests.py --filter terminal_complete
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-term-complete-"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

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


def _make_tree() -> Path:
    root = Path(tempfile.mkdtemp(prefix="ethos-term-complete-tree-"))
    (root / "Documents").mkdir()
    (root / "Downloads").mkdir()
    (root / "do-not-show.txt").write_text("x")
    (root / ".hidden_dir").mkdir()
    (root / "docs.txt").write_text("x")
    return root


def test_line_context() -> None:
    _t, word, cmd = term._line_context("ls /ho", None)
    check("word after space is the last token", word == "/ho" and cmd is False, f"{word!r} {cmd}")
    _t, word, cmd = term._line_context("  git che", None)
    check("command word is not the first token", word == "che" and cmd is False, f"{word!r} {cmd}")
    _t, word, cmd = term._line_context("  ", None)
    check("blank line is command position with empty word", word == "" and cmd is True, f"{word!r} {cmd}")
    _t, word, cmd = term._line_context("ls | gr", None)
    check("token after pipe is a command position", word == "gr" and cmd is True, f"{word!r} {cmd}")
    _t, word, cmd = term._line_context("cd /home && ls", 8)
    check("cursor limits the line", word == "/home" and cmd is False, f"{word!r} {cmd}")
    _t, word, cmd = term._line_context("cd /home && ls", 14)
    check("cursor after && sees the next command word", word == "ls" and cmd is True, f"{word!r} {cmd}")


def test_path_candidates() -> None:
    root = _make_tree()
    cwd = str(root)
    home = str(root)
    out = term._path_candidates("Do", cwd, home)
    values = [s["value"] for s in out]
    check("dirs sort before files", values[:2] == ["Documents/", "Downloads/"], str(values))
    check("kind/label/replace shape", out[0]["kind"] == "dir" and out[0]["label"] == "Documents/"
          and out[0]["replace"] == "word", str(out[0]))
    lower = [s["value"] for s in term._path_candidates("do", cwd, home)]
    check("prefix filter keeps only matching files",
          lower == ["do-not-show.txt", "docs.txt"], str(lower))
    check("hidden entries skipped unless prefix starts with dot",
          all(not v.startswith(".") for v in values) and ".hidden_dir" not in values, str(values))
    hidden = term._path_candidates(".hi", cwd, home)
    check("hidden dir completes when prefix is dotted",
          [s["value"] for s in hidden] == [".hidden_dir/"], str(hidden))
    nested = term._path_candidates("Documents/", cwd, home)
    check("directory with slash lists its contents only",
          nested == [], str(nested))
    abs_prefix = f"{root}/Down"
    absolute = term._path_candidates(abs_prefix, "/nonexistent", home)
    check("absolute path ignores cwd",
          [s["value"] for s in absolute] == [f"{root}/Downloads/"], str(absolute))
    tilde = term._path_candidates("~/Doc", cwd, home)
    check("~/ expands against the target home",
          [s["value"] for s in tilde] == ["~/Documents/"], str(tilde))
    check("~otheruser is not resolved", term._path_candidates("~root/x", cwd, home) == [])
    # Unreadable directory: no error, empty list.
    locked = Path(tempfile.mkdtemp(prefix="ethos-term-complete-locked-"))
    (locked / "secret").mkdir()
    os.chmod(locked, 0)
    try:
        if os.geteuid() != 0:  # root ignores permission bits
            check("unreadable directory degrades to no suggestions",
                  term._path_candidates("sec", str(locked), home) == [])
    finally:
        os.chmod(locked, stat.S_IRWXU)


def test_command_candidates() -> None:
    bindir = Path(tempfile.mkdtemp(prefix="ethos-term-complete-bin-"))
    tool = bindir / "ethos-testtool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    not_exec = bindir / "ethos-testdata"
    not_exec.write_text("x")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}{os.pathsep}{old_path}"
    try:
        out = term._command_candidates("ethos-test")
        values = [s["value"] for s in out]
        check("executable from PATH is suggested", "ethos-testtool" in values, str(values))
        check("non-executable file is skipped", "ethos-testdata" not in values, str(values))
        check("command suggestions use kind=command", all(s["kind"] == "command" for s in out), str(out))
        builtin = term._command_candidates("cd")
        check("shell builtin is suggested", any(s["value"] == "cd" for s in builtin), str(builtin))
        check("tokens with slash are not command-completed", term._command_candidates("./x") == [])
    finally:
        os.environ["PATH"] = old_path


def test_complete_line_and_history() -> None:
    root = _make_tree()
    cwd = str(root)
    home = str(root)
    history = ["cd /tmp", "git status", "git stash", "ls -la"]
    _word, cmd, out = term._complete_line("git", None, cwd, home, history)
    kinds = [s["kind"] for s in out]
    check("history prefix match returns full lines", "history" in kinds, str(out))
    check("history suggestions replace the whole line",
          all(s["replace"] == "line" for s in out if s["kind"] == "history"), str(out))
    _word, _cmd, out = term._complete_line("git s", None, cwd, home, history)
    values = [s["value"] for s in out]
    check("newest matching history comes first", values[:1] == ["git stash"], str(values))
    _word, _cmd, out = term._complete_line("ls ", None, cwd, home, history)
    check("trailing space does not replay history", all(s["kind"] != "history" for s in out), str(out))
    _word, _cmd, out = term._complete_line("cat Do", None, cwd, home, history)
    check("file-argument token completes paths",
          "Documents/" in [s["value"] for s in out], str(out))
    _word, _cmd, out = term._complete_line("ec", None, cwd, home, history)
    check("first token completes command names",
          any(s["value"] == "echo" and s["kind"] == "command" for s in out), str(out))
    _word, _cmd, out = term._complete_line("cat | ca", None, cwd, home, history)
    check("command after pipe is completed as a command",
          any(s["value"] == "cat" and s["kind"] == "command" for s in out), str(out))


def test_history_store() -> None:
    username = "complete-test-user"
    store = term._terminal_history_store()
    store.save({username: []})
    check("empty history loads empty", term._load_history(username) == [])
    for i in range(term._TERM_HISTORY_CAP + 10):
        term._record_history(username, f"echo {i}")
    entries = term._load_history(username)
    check("history is capped", len(entries) == term._TERM_HISTORY_CAP, str(len(entries)))
    check("newest command survives the cap", entries[-1] == f"echo {term._TERM_HISTORY_CAP + 9}", entries[-1])
    check("oldest commands are trimmed", entries[0] == "echo 10", entries[0])
    last_len = len(entries)
    term._record_history(username, f"echo {term._TERM_HISTORY_CAP + 9}")
    check("consecutive duplicates are skipped", len(term._load_history(username)) == last_len)
    check("blank commands are ignored", term._record_history(username, "   ") is False)
    check("over-long command is truncated",
          term._record_history(username, "x" * (term._TERM_HISTORY_MAX_CMD + 100))
          and term._load_history(username)[-1] == "x" * term._TERM_HISTORY_MAX_CMD)
    store.save({})


def _api_client() -> TestClient:
    app = FastAPI()
    app.include_router(term.router)

    @app.middleware("http")
    async def fake_auth(request, call_next):
        role = request.headers.get("x-test-role")
        if role:
            request.state.current_user = {"id": "t", "username": "api-test-user", "role": role}
        return await call_next(request)

    return TestClient(app, raise_server_exceptions=False)


def test_api() -> None:
    client = _api_client()
    user = {"x-test-role": "user"}
    admin = {"x-test-role": "admin"}

    response = client.post("/api/terminal/complete", json={"target": "host", "line": "ls "})
    check("complete requires auth (401)", response.status_code == 401, str(response.status_code))
    response = client.post("/api/terminal/complete", json={"target": "host", "line": "ls "}, headers=user)
    check("complete is admin-only (403)", response.status_code == 403, str(response.status_code))
    response = client.post("/api/terminal/complete", json={"target": "nope:nope", "line": ""}, headers=admin)
    check("complete rejects invalid target (400)", response.status_code == 400, str(response.status_code))
    response = client.post("/api/terminal/complete", json={"target": "host", "line": "x" * 5000}, headers=admin)
    check("complete rejects over-long lines (400)", response.status_code == 400, str(response.status_code))

    response = client.post("/api/terminal/history", json={"command": "echo hello"},
                           headers=user)
    check("history is admin-only (403)", response.status_code == 403, str(response.status_code))

    # Point the session cwd/home at a temp tree so completion is deterministic.
    root = _make_tree()
    original_pane = term._pane_current_path
    original_home = term._session_home
    term._pane_current_path = lambda sid: str(root)
    term._session_home = lambda target: str(root)
    try:
        response = client.post(
            "/api/terminal/history", json={"command": "git status"}, headers=admin
        )
        check("history record returns ok", response.status_code == 200 and response.json().get("ok") is True,
              response.text)
        response = client.post(
            "/api/terminal/complete",
            json={"target": "host", "sid": "sid-1234-abcd", "line": "git st"},
            headers=admin,
        )
        body = response.json() if response.status_code == 200 else {}
        check("recorded history is suggested by prefix",
              response.status_code == 200
              and any(s["kind"] == "history" and s["value"] == "git status" for s in body.get("suggestions", [])),
              response.text)
        response = client.post(
            "/api/terminal/complete",
            json={"target": "host", "sid": "sid-1234-abcd", "line": "cat Down"},
            headers=admin,
        )
        body = response.json() if response.status_code == 200 else {}
        check("complete returns path suggestions from the session cwd",
              response.status_code == 200
              and any(s["value"] == "Downloads/" for s in body.get("suggestions", []))
              and body.get("cwd") == str(root), response.text)
    finally:
        term._pane_current_path = original_pane
        term._session_home = original_home
        term._terminal_history_store().save({})


def main() -> int:
    test_line_context()
    test_path_candidates()
    test_command_candidates()
    test_complete_line_and_history()
    test_history_store()
    test_api()
    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
