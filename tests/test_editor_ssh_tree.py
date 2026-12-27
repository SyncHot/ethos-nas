#!/usr/bin/env python3
"""Tests for editor SSH tree + file read (#532).

Unit tests with mocked SSH transport; no real network.
"""

import os
import shutil
import tempfile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-edssh-tree-unit-"))
os.environ["ETHOS_DATA_DIR"] = str(_DATA_DIR)

from backend.services import editor_ssh_service as svc  # noqa: E402

FAKE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nunit-test-key\n-----END OPENSSH PRIVATE KEY-----\n"


def _payload():
    return {
        "name": "dev-box",
        "hostname": "192.168.1.50",
        "port": 22,
        "user": "dev",
        "auth_type": "key",
        "private_key": FAKE_KEY,
    }


class FakeProc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_list_tree():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    # mock list_projects transport
    orig_run = svc._run_ssh
    try:
        svc._run_ssh = lambda *a, **k: FakeProc(
            0,
            "src\t.git,package.json\nREADME.md\t\n",
            "",
        )
        out = svc.list_projects(internal, "/home/dev")
        assert out["path"] == "/home/dev"
        assert len(out["entries"]) == 2
        names = {e["name"] for e in out["entries"]}
        assert "src" in names and "README.md" in names
        print("[PASS] list_tree (list_projects) returns entries with markers")
    finally:
        svc._run_ssh = orig_run


def test_read_file_success():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    orig_run = svc._run_ssh
    calls = []

    def fake_run(rec_, cmd, timeout=15, verbose=False):
        calls.append(cmd)
        if "test -f" in cmd:
            return FakeProc(0, "42\n", "")
        return FakeProc(0, "hello world\n", "")

    try:
        svc._run_ssh = fake_run
        out = svc.read_file(internal, "/home/dev/file.txt")
        assert out["path"] == "/home/dev/file.txt"
        assert out["content"] == "hello world\n"
        print("[PASS] read_file returns content for small text file")
    finally:
        svc._run_ssh = orig_run


def test_read_file_too_large():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    orig_run = svc._run_ssh
    try:
        svc._run_ssh = lambda *a, **k: FakeProc(0, str(svc.MAX_FILE_READ_BYTES + 1) + "\n", "")
        try:
            svc.read_file(internal, "/home/dev/big.bin")
            assert False, "should raise"
        except svc.SshError as exc:
            assert "File too large" in str(exc)
            print("[PASS] read_file rejects files larger than limit")
    finally:
        svc._run_ssh = orig_run


def test_read_file_binary():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    orig_run = svc._run_ssh

    def fake_run(rec_, cmd, timeout=15, verbose=False):
        if "test -f" in cmd:
            return FakeProc(0, "10\n", "")
        return FakeProc(0, "abc\x00def", "")

    try:
        svc._run_ssh = fake_run
        try:
            svc.read_file(internal, "/home/dev/binary.bin")
            assert False, "should raise binary"
        except svc.SshError as exc:
            assert "File is binary" in str(exc)
            print("[PASS] read_file detects binary via null byte")
    finally:
        svc._run_ssh = orig_run


def test_read_file_not_found():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    orig_run = svc._run_ssh
    try:
        svc._run_ssh = lambda *a, **k: FakeProc(42, "", "")
        try:
            svc.read_file(internal, "/nope/file.txt")
            assert False
        except svc.SshError as exc:
            assert "File not found" in str(exc)
            print("[PASS] read_file reports missing file")
    finally:
        svc._run_ssh = orig_run


def test_path_validation():
    rec = svc.create_host("alice", _payload())
    internal = svc.get_host_internal("alice", False, rec["id"])
    for bad in ["relative/path", "/x" * 3000]:
        try:
            svc.read_file(internal, bad)
            assert False
        except ValueError:
            pass
    print("[PASS] read_file validates path")


if __name__ == "__main__":
    try:
        test_list_tree()
        test_read_file_success()
        test_read_file_too_large()
        test_read_file_binary()
        test_read_file_not_found()
        test_path_validation()
    finally:
        shutil.rmtree(_DATA_DIR, ignore_errors=True)
    print("All checks passed")
