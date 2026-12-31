#!/usr/bin/env python3
"""Tests — Editor SSH remote-host manager (#525).

Part A (unit, no server): encrypted store at rest, CRUD validation/limits,
connection-test error mapping and project listing against a mocked SSH
transport (no real network).

Part B (API, needs a running instance): CRUD over HTTP, readable 4xx on bad
data (never 500), connection test to a closed loopback port gives a readable
error, secrets never appear in API responses.

Run:  .venv/bin/python run_tests.py --filter editor_ssh
      ETHOS_TEST_BASE=http://127.0.0.1:9001 to target a non-default port.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER", "marcin")
PASS = os.environ.get("ETHOS_TEST_PASS") or os.environ.get("ETHOS_TEST_PASSWORD") or ""

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


# ── Part A: unit tests against the service with a temp DATA_DIR ─────────────

_DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-edssh-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(_DATA_DIR)

from backend.services import editor_ssh_service as svc  # noqa: E402

FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nunit-test-key\n-----END OPENSSH PRIVATE KEY-----\n"
FAKE_PW = "S3cr…w!"


def _payload(**over):
    base = {
        "name": "dev-box",
        "hostname": "192.168.1.50",
        "port": 22,
        "user": "dev",
        "auth_type": "key",
        "private_key": FAKE_KEY,
    }
    base.update(over)
    return base


def unit_tests() -> None:
    print("Part A — service unit tests (mocked transport)")

    # validation
    for bad, why in [
        (_payload(port=0), "port 0"),
        (_payload(port=70000), "port too big"),
        (_payload(hostname="bad host;rm -rf /"), "hostname with spaces/shell chars"),
        (_payload(user="ROOT!"), "invalid user"),
        (_payload(private_key=""), "empty key"),
        (_payload(auth_type="magic"), "unknown auth_type"),
    ]:
        try:
            svc.create_host("alice", bad)
            check(f"validation rejects {why}", False, "no error raised")
        except ValueError:
            check(f"validation rejects {why}", True)
        except Exception as exc:  # noqa: BLE001
            check(f"validation rejects {why}", False, f"wrong exception {type(exc).__name__}")

    # CRUD + per-user limit
    rec = svc.create_host("alice", _payload())
    check(
        "create returns public view without secrets",
        bool(rec.get("id")) and "blob" not in rec and rec["hostname"] == "192.168.1.50",
    )
    listed = svc.list_hosts("alice", False)
    check("list shows own host", any(h["id"] == rec["id"] for h in listed))
    check("list hides other users' hosts", not svc.list_hosts("bob", False))
    upd = svc.update_host("alice", False, rec["id"], _payload(name="renamed", port=2222))
    check("update changes name/port", upd["name"] == "renamed" and upd["port"] == 2222)
    try:
        svc.update_host("bob", False, rec["id"], _payload())
        check("non-owner cannot update", False, "no error")
    except PermissionError:
        check("non-owner cannot update", True)
    check("admin can update any host", bool(svc.update_host("root", True, rec["id"], _payload(name="admin-edit"))))

    # secrets encrypted at rest — the store file must not contain plaintext
    store_file = _DATA_DIR / "editor_ssh_hosts.json"
    raw = store_file.read_text() if store_file.exists() else ""
    check("store file exists", bool(raw))
    check("plaintext key not in store", FAKE_KEY not in raw and "unit-test-key" not in raw)
    svc.create_host("alice", _payload(name="pw-host", auth_type="password", password=FAKE_PW, private_key=None))
    raw = store_file.read_text()
    check("plaintext password not in store", FAKE_PW not in raw)

    made = 0
    while made < svc.MAX_HOSTS_PER_USER * 2:  # fill past the limit; must stop with ValueError
        try:
            svc.create_host("alice", _payload(name=f"h{made}"))
            made += 1
        except ValueError:
            break
    check(
        f"host limit {svc.MAX_HOSTS_PER_USER}/user enforced",
        made < svc.MAX_HOSTS_PER_USER * 2,
        f"created {made} without error",
    )

    # delete
    svc.delete_host("alice", False, rec["id"])
    check("delete removes host", not any(h["id"] == rec["id"] for h in svc.list_hosts("alice", False)))
    try:
        svc.delete_host("alice", False, rec["id"])
        check("delete twice → KeyError", False)
    except KeyError:
        check("delete twice → KeyError", True)

    # connection test — mocked transport
    internal = svc.get_host_internal(
        "alice", False, [h for h in svc.list_hosts("alice", True) if h["name"] == "pw-host"][0]["id"]
    )

    class FakeProc:
        def __init__(self, rc=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    ok_proc = FakeProc(
        0, "Linux 6.6.0\n", "debug1: Remote protocol version 2.0, remote software version OpenSSH_9.6p1 Debian\n"
    )
    orig_run = svc._run_ssh
    try:
        svc._run_ssh = lambda *a, **k: ok_proc
        res = svc.test_connection(internal)
        check(
            "test_connection returns server version + banner",
            bool(res.get("ok")) and res.get("server_version") == "OpenSSH_9.6p1" and "Linux" in res.get("banner", ""),
        )

        svc._run_ssh = lambda *a, **k: FakeProc(255, "", "ssh: connect to host port 22: Connection refused\r\n")
        try:
            svc.test_connection(internal)
            check("refused → readable SshError", False)
        except svc.SshError as exc:
            check("refused → readable SshError", "Connection refused" in str(exc))

        svc._run_ssh = lambda *a, **k: FakeProc(255, "", "Permission denied (publickey,password).\r\n")
        try:
            svc.test_connection(internal)
            check("auth failure → readable SshError", False)
        except svc.SshError as exc:
            check("auth failure → readable SshError", "Authentication failed" in str(exc))

        # secret masking: stderr containing the password must never surface it
        svc._run_ssh = lambda *a, **k: FakeProc(255, "", f"boom {FAKE_PW} boom\r\n")
        try:
            svc.test_connection(internal)
            check("unmapped error masked", False)
        except svc.SshError as exc:
            check("unmapped error masked", FAKE_PW not in str(exc))
    finally:
        svc._run_ssh = orig_run

    # _run_ssh transport details (no real network): timeout + missing ssh binary
    orig_popen_run = subprocess.run
    try:
        subprocess.run = lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="ssh", timeout=1))
        try:
            svc._run_ssh(internal, "uname -sr")
            check("_run_ssh maps TimeoutExpired", False)
        except svc.SshError as exc:
            check("_run_ssh maps TimeoutExpired", "Timeout" in str(exc))
        subprocess.run = lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("ssh"))
        try:
            svc._run_ssh(internal, "uname -sr")
            check("_run_ssh maps missing ssh binary", False)
        except svc.SshError as exc:
            check("_run_ssh maps missing ssh binary", "ssh binary" in str(exc))
    finally:
        subprocess.run = orig_popen_run

    # password auth without sshpass → readable error, never argv
    orig_which = shutil.which
    try:
        shutil.which = lambda name: None
        pw_rec = {**internal, "_auth_type": "password", "_secret": FAKE_PW}
        try:
            svc._prepare_auth(pw_rec)
            check("password without sshpass → SshError", False)
        except svc.SshError as exc:
            check("password without sshpass → SshError", "sshpass" in str(exc))
    finally:
        shutil.which = orig_which

    # project listing — mocked transport
    list_proc = FakeProc(
        0,
        "webapp\t.git,package.json\napi\tpyproject.toml\nscripts\t\nnotes\t.git,ethos-nas\n",
        "",
    )
    try:
        svc._run_ssh = lambda *a, **k: list_proc
        out = svc.list_projects(internal, "/home/dev/projects")
        entries = {e["name"]: e for e in out["entries"]}
        check("listdir returns entries", len(entries) == 4)
        check(
            "markers parsed",
            entries["webapp"]["markers"] == [".git", "package.json"]
            and entries["notes"]["markers"] == [".git", "ethos-nas"],
        )
        check("entry paths joined", entries["api"]["path"] == "/home/dev/projects/api")
        svc._run_ssh = lambda *a, **k: FakeProc(42, "", "")
        try:
            svc.list_projects(internal, "/nope")
            check("missing dir → readable SshError", False)
        except svc.SshError as exc:
            check("missing dir → readable SshError", "not found" in str(exc).lower())
    finally:
        svc._run_ssh = orig_run

    # write_file — mocked transport
    class WriteFakeProc:
        def __init__(self, rc=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    # success path
    svc._run_ssh = lambda *a, **k: WriteFakeProc(0, "", "")
    try:
        res = svc.write_file(internal, "/tmp/test.txt", "hello world")
        check("write_file success returns ok", res.get("ok") is True and res.get("path") == "/tmp/test.txt")
    except Exception as exc:
        check("write_file success returns ok", False, str(type(exc).__name__))

    # conflict mtime → HTTPException 409
    def stat_then_write(cmd, *a, **k):
        if "stat -c %Y" in cmd:
            return WriteFakeProc(0, "1234567890", "")
        return WriteFakeProc(0, "", "")

    svc._run_ssh = lambda *a, **k: stat_then_write(a[1])
    try:
        from fastapi import HTTPException

        svc.write_file(internal, "/tmp/test.txt", "new", expected_mtime=111)
        check("write_file conflict mtime raises 409", False)
    except HTTPException as exc:
        check("write_file conflict mtime raises 409", exc.status_code == 409 and "Conflict" in str(exc.detail))
    except Exception as exc:
        check("write_file conflict mtime raises 409", False, str(type(exc).__name__))

    # size guard
    try:
        svc.write_file(internal, "/tmp/big.txt", "a" * (svc.MAX_FILE_WRITE_BYTES + 10))
        check("write_file size guard rejects oversize", False)
    except svc.SshError as exc:
        check("write_file size guard rejects oversize", "too large" in str(exc).lower())
    except Exception as exc:
        check("write_file size guard rejects oversize", False, str(type(exc).__name__))

    # binary guard
    try:
        svc.write_file(internal, "/tmp/bin.txt", "abc\x00def")
        check("write_file binary guard rejects null byte", False)
    except svc.SshError as exc:
        check("write_file binary guard rejects null byte", "binary" in str(exc).lower())
    except Exception as exc:
        check("write_file binary guard rejects null byte", False, str(type(exc).__name__))

    for bad_path in ["relative/path", "/x" * 3000, "/bad\x00path"]:
        try:
            svc.list_projects(internal, bad_path)
            check(f"path validation rejects {bad_path[:12]!r}", False)
        except ValueError:
            check(f"path validation rejects {bad_path[:12]!r}", True)

    # regression guard: list_projects command shape, ASCII, bash -n
    captured_cmd = {}

    def capture_run(rec, cmd, **kw):
        captured_cmd["cmd"] = cmd

        class FakeProc:
            returncode = 0
            stdout = "a\tb\n"
            stderr = ""

        return FakeProc()

    svc._run_ssh = capture_run
    svc.list_projects(internal, "/home/dev/projects")
    cmd_no_sudo = captured_cmd["cmd"]
    check("list_projects command ASCII only", all(ord(c) < 128 for c in cmd_no_sudo))
    check("list_projects command has no smart quote", "\u201d" not in cmd_no_sudo and "\u201c" not in cmd_no_sudo)
    bash_ok = subprocess.run(["bash", "-n"], input=cmd_no_sudo, text=True).returncode == 0
    check("list_projects command parses with bash -n (no sudo)", bash_ok)

    # with sudo enabled
    internal_sudo = {**internal, "sudo_enabled": True}
    svc.list_projects(internal_sudo, "/home/dev/projects")
    cmd_sudo = captured_cmd["cmd"]
    check("list_projects sudo command ASCII only", all(ord(c) < 128 for c in cmd_sudo))
    check("list_projects sudo command has no smart quote", "\u201d" not in cmd_sudo and "\u201c" not in cmd_sudo)
    bash_ok_sudo = subprocess.run(["bash", "-n"], input=cmd_sudo, text=True).returncode == 0
    check("list_projects sudo command parses with bash -n", bash_ok_sudo)


# ── Part B: API tests against a running instance ─────────────────────────────


def api(method: str, path: str, token: str | None = None, body: dict | None = None) -> tuple[int, dict | None]:
    url = BASE + path
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Only http(s) URLs are allowed for ETHOS_TEST_BASE: {BASE!r}")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)  # nosec B310 — scheme-guarded above
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310 — scheme-guarded above
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            parsed_body = json.loads(raw)
            return e.code, parsed_body if isinstance(parsed_body, dict) else {"_raw": str(parsed_body)}
        except Exception:
            return e.code, {"_raw": raw}


def api_tests() -> None:
    print("Part B — API tests against running instance")
    if not PASS:
        print("  [SKIP] ETHOS_TEST_PASSWORD not set")
        return
    code, data = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if code != 200 or not isinstance(data, dict):
        check("login", False, f"HTTP {code}")
        return
    token = data["token"]

    # create + list (no secrets in responses)
    code, rec = api("POST", "/api/editor/ssh/hosts", token, _payload(name="api-host"))
    check("POST /hosts → 201", code == 201 and isinstance(rec, dict) and bool(rec.get("id")), f"HTTP {code}")
    host_id = (rec or {}).get("id", "")
    code, listing = api("GET", "/api/editor/ssh/hosts", token)
    dump = json.dumps(listing or {})
    check(
        "GET /hosts lists the new host",
        code == 200 and any(h.get("id") == host_id for h in (listing or {}).get("hosts", [])),
    )
    check(
        "no secret material in API responses", "private_key" not in dump and "blob" not in dump and FAKE_KEY not in dump
    )

    # bad data → readable 4xx, never 500
    code, _ = api("POST", "/api/editor/ssh/hosts", token, _payload(hostname="bad host;rm"))
    check("invalid hostname → 4xx", code in (400, 422), f"HTTP {code}")
    code, _ = api("POST", "/api/editor/ssh/hosts", token, _payload(port=99999))
    check("invalid port → 4xx", code in (400, 422), f"HTTP {code}")
    code, _ = api("POST", "/api/editor/ssh/hosts", token, _payload(private_key=None))
    check("missing key for key-auth → 4xx", code in (400, 422), f"HTTP {code}")

    # update + projects validation
    code, upd = api("PUT", f"/api/editor/ssh/hosts/{host_id}", token, _payload(name="api-host-2", port=2222))
    check("PUT /hosts updates", code == 200 and (upd or {}).get("name") == "api-host-2")
    code, _ = api("GET", f"/api/editor/ssh/hosts/{host_id}/projects?path=relative", token)
    check("relative project path → 4xx", code in (400, 422), f"HTTP {code}")

    # connection test to a closed loopback port → readable 4xx (never 500)
    code, body = api(
        "POST",
        f"/api/editor/ssh/hosts/{host_id}/test",
        token,
        _payload(name="loop", hostname="127.0.0.1", port=1, user="nobody"),
    )
    detail = str((body or {}).get("detail", ""))
    check("connection test failure → readable 4xx", code == 400 and bool(detail), f"HTTP {code} {detail[:80]}")

    # unknown host → 404
    code, _ = api("POST", "/api/editor/ssh/hosts/deadbeef/test", token)
    check("unknown host → 404", code == 404, f"HTTP {code}")

    # cleanup
    code, _ = api("DELETE", f"/api/editor/ssh/hosts/{host_id}", token)
    check("DELETE /hosts → 204", code == 204, f"HTTP {code}")


def main() -> int:
    try:
        unit_tests()
        api_tests()
    finally:
        shutil.rmtree(_DATA_DIR, ignore_errors=True)
    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
