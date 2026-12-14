"""Remote fixtures — create test fixtures INSIDE a remote guest over SSH.

`fixture_dir.py` solves cross-user permissions on the TEST host's filesystem.
When `ETHOS_TEST_BASE` points at a server running on another machine (the QA
VM), host-side /tmp paths are invisible to it: the guest answers 400 "Not a
directory" for every fixture path the test hands to the API (issue #75).

`RemoteFixtures` mirrors the small set of filesystem/git operations the editor
E2E needs, but executes them inside the guest over ssh, so the test can hand
guest-side paths to the API and assert on guest-side state.

Cross-user note: on the guest the server runs as the `ethos-nas` service user
while fixtures are created by the SSH login user (`qa`). Every script here
runs under `umask 000`, so all fixture files/dirs are world read/write and
the service user can operate on them; git's "dubious ownership" refusal is
already handled app-side by the editor router (`safe.directory=*`,
docs/editor-git-cross-user.md). The guest is a disposable QA VM, so world-
writable /tmp fixtures are acceptable there — local mode keeps using
`fixture_dir.py` semantics.

Activation (see test_editor.setup_remote_fixtures):
  1. `ETHOS_TEST_FIXTURE_SSH="user@host:port"` — explicit target (also accepts
     `user@host` or bare `host[:port]`; default port 22).
  2. Auto-detect: when `ETHOS_TEST_BASE` is set and a probe shows the server
     cannot see local fixture paths, derive the target from the base URL's
     hostname + `ETHOS_TEST_SSH_PORT` (default 18191, the QA VM convention)
     + `ETHOS_TEST_USER`.

Auth: the password comes from `ETHOS_TEST_PASSWORD` and is handed to sshpass
via the `SSHPASS` environment variable — never on a command line. Requires
`sshpass` on the test host and `git` in the guest.
"""

import base64
import os
import shlex
import subprocess


class RemoteFixtures:
    """Filesystem + git fixture operations executed inside a remote guest."""

    def __init__(self, spec: str, password: str):
        # spec: user@host:port | user@host | host[:port]
        if "@" in spec:
            user, rest = spec.split("@", 1)
        else:
            user, rest = os.environ.get("ETHOS_TEST_USER", "qa"), spec
        if ":" in rest:
            host, port_s = rest.rsplit(":", 1)
            port = int(port_s)
        else:
            host, port = rest, 22
        if not user or not host:
            raise ValueError(f"invalid fixture SSH spec: {spec!r}")
        self.user, self.host, self.port = user, host, port
        self._env = {**os.environ, "SSHPASS": password}

    # ── transport ──────────────────────────────────────────────────────────

    def run(self, script: str, timeout: int = 120) -> str:
        """Run a bash script inside the guest; return stdout. Raises on failure.

        The script travels base64-encoded on the command line (not stdin) so
        sshpass's password pty cannot interfere with it, and every script runs
        under `umask 000` for cross-user service access (see module docstring).
        """
        b64 = base64.b64encode(script.encode()).decode()
        cmd = [
            "sshpass",
            "-e",
            "ssh",
            "-p",
            str(self.port),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",  # VM recreation changes the host key
            "-o",
            "ConnectTimeout=10",
            f"{self.user}@{self.host}",
            f"umask 000; echo {b64} | base64 -d | bash",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self._env)
        except FileNotFoundError as e:
            raise RuntimeError("sshpass not found — install it to run fixtures against a remote target") from e
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"remote fixture command timed out after {timeout}s") from e
        if r.returncode != 0:
            raise RuntimeError(f"remote fixture failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout

    @staticmethod
    def _q(*args: str) -> str:
        return " ".join(shlex.quote(a) for a in args)

    # ── filesystem ─────────────────────────────────────────────────────────

    def tmpdir(self, prefix: str = "ethos-", writable: bool = True) -> str:
        """mktemp -d inside the guest + chmod (777 writable / 755 readable),
        mirroring fixture_dir.service_*_tmpdir so the service user can act."""
        mode = "777" if writable else "755"
        out = self.run(
            f'set -e; d=$(mktemp -d {self._q("/tmp/" + prefix + "XXXXXX")}); chmod {mode} "$d"; printf "%s" "$d"'
        )
        return out.strip().splitlines()[-1]

    def mkdir_p(self, path: str) -> None:
        self.run(f"mkdir -p {self._q(path)}")

    def write_file(self, path: str, content: str) -> None:
        b64 = base64.b64encode(content.encode()).decode()
        self.run(f"echo {b64} | base64 -d > {self._q(path)}")

    def append_file(self, path: str, content: str) -> None:
        b64 = base64.b64encode(content.encode()).decode()
        self.run(f"echo {b64} | base64 -d >> {self._q(path)}")

    def chmod(self, path: str, mode: int) -> None:
        self.run(f"chmod {mode:o} {self._q(path)}")

    def exists(self, path: str) -> bool:
        return self.run(f"[ -e {self._q(path)} ] && echo yes || echo no").strip() == "yes"

    def isdir(self, path: str) -> bool:
        return self.run(f"[ -d {self._q(path)} ] && echo yes || echo no").strip() == "yes"

    def rmtree(self, path: str) -> None:
        """rm -rf; cleanup must never mask test results (mirrors ignore_errors)."""
        try:
            self.run(f"rm -rf {self._q(path)}")
        except RuntimeError as e:
            print(f"  [warn] remote cleanup failed for {path}: {e}")

    # ── git ────────────────────────────────────────────────────────────────

    def git(self, repo: str, *args: str) -> None:
        self.run("set -e; git -C " + self._q(repo) + " " + " ".join(shlex.quote(a) for a in args))

    def init_bare(self, path: str) -> None:
        self.run(f"git init -q --bare {self._q(path)}")

    def make_repo(self, root: str) -> str:
        """Init a repo with one committed probe.txt; returns the file's path.
        Mirrors test_editor.make_repo (same branch, identity and content)."""
        probe = root.rstrip("/") + "/probe.txt"
        content_b64 = base64.b64encode(b"ui editor probe\nline two\n").decode()
        q = self._q
        self.run(f"""set -e
git init -q -b main {q(root)}
git -C {q(root)} config user.email ethos-test@example.com
git -C {q(root)} config user.name 'EthOS Test'
echo {content_b64} | base64 -d > {q(probe)}
git -C {q(root)} add -A
git -C {q(root)} commit -qm 'initial commit'""")
        return probe

    def commit_file(self, repo: str, relpath: str, content: str, msg: str) -> None:
        """Write a file in the repo and commit it on the current branch.
        Mirrors test_editor.commit_file."""
        p = f"{repo.rstrip('/')}/{relpath}"
        b64 = base64.b64encode(content.encode()).decode()
        q = self._q
        pre = f"mkdir -p {q(p.rsplit('/', 1)[0])}\n" if "/" in relpath else ""
        self.run(f"""set -e
{pre}echo {b64} | base64 -d > {q(p)}
git -C {q(repo)} add -A
git -C {q(repo)} commit -qm {q(msg)}""")
