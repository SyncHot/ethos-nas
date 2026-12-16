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
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path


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

    def home_tmpdir(self, prefix: str = "ethos-", writable: bool = True) -> str:
        """mktemp -d under the SSH user's home + chmod (777/755), like tmpdir().

        Use when the SERVER must access the fixture as a non-admin identity:
        path_scope allows own home + SHARED_ROOTS (/mnt, /media) only — guest
        /tmp paths are filtered out of scans (#106).
        """
        mode = "777" if writable else "755"
        out = self.run(f'set -e; d=$(mktemp -d "$HOME/{prefix}XXXXXX"); chmod {mode} "$d"; printf "%s" "$d"')
        return out.strip().splitlines()[-1]

    def mkdir_p(self, path: str) -> None:
        self.run(f"mkdir -p {self._q(path)}")

    def write_file(self, path: str, content: str) -> None:
        b64 = base64.b64encode(content.encode()).decode()
        self.run(f"echo {b64} | base64 -d > {self._q(path)}")

    def write_bytes(self, path: str, content: bytes) -> None:
        b64 = base64.b64encode(content).decode()
        self.run(f"echo {b64} | base64 -d > {self._q(path)}")

    def read_bytes(self, path: str) -> bytes:
        return base64.b64decode(self.run(f"base64 -w0 {self._q(path)}").strip())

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
        """rm -rf after relaxing modes; cleanup must never mask test results."""
        try:
            # Files created by the service user (with UMask=000 on QA VM) can
            # still carry restrictive modes; make the fixture tree writable
            # before removing so a later read-only cleanup cannot fail with EACCES.
            self.run(f"chmod -R a+rwX {self._q(path)} 2>/dev/null || true; rm -rf {self._q(path)}")
        except RuntimeError as e:
            print(f"  [warn] remote cleanup failed for {path}: {e}")

    def remove_file(self, path: str) -> None:
        """rm -f a single file; cleanup must never mask test results."""
        try:
            self.run(f"rm -f {self._q(path)}")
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


class FixtureBackend:
    """Dispatch fixture operations to the host (local target) or the guest (remote).

    Tests should use this instead of calling ``service_*_tmpdir`` + ``os``/``shutil``
    directly, so the same file runs against an isolated local instance and against
    the QA VM (``ETHOS_TEST_BASE``).
    """

    def __init__(self, remote: "RemoteFixtures | None" = None):
        self.remote = remote
        self.is_remote = remote is not None

    @classmethod
    def from_env(cls, base: str, user: str | None = None, password: str | None = None) -> "FixtureBackend":
        """Pick the backend from ``ETHOS_TEST_FIXTURE_SSH`` or the base URL.

        Local targets (localhost:9000/9001/9002 and any localhost port other than
        the QA-VM forward 18190) keep using the host filesystem. The VM forward
        (18190) or a non-local host means fixtures must live in the guest.
        """
        spec = os.environ.get("ETHOS_TEST_FIXTURE_SSH", "").strip()
        parsed = urllib.parse.urlparse(base or "")
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        local = host in ("localhost", "127.0.0.1", "::1")
        if not spec and local and port != 18190:
            return cls(None)
        password = password or os.environ.get("ETHOS_TEST_PASSWORD", "")
        if not password:
            raise RuntimeError("ETHOS_TEST_PASSWORD is required for remote fixtures")
        if not spec:
            ssh_host = os.environ.get("ETHOS_TEST_SSH_HOST") or ("localhost" if local else host)
            ssh_port = os.environ.get("ETHOS_TEST_SSH_PORT") or ("18191" if local else "22")
            spec = f"{user or os.environ.get('ETHOS_TEST_USER', 'qa')}@{ssh_host}:{ssh_port}"
        return cls(RemoteFixtures(spec, password))

    def run(self, script: str, timeout: int = 120) -> str:
        """Run a bash script inside the guest (remote mode only)."""
        if self.remote is None:
            raise RuntimeError("run() requires a remote fixture backend")
        return self.remote.run(script, timeout=timeout)

    # ── filesystem ─────────────────────────────────────────────────────────

    def tmpdir(self, prefix: str = "ethos-", writable: bool = True) -> str:
        if self.remote is not None:
            return self.remote.tmpdir(prefix=prefix, writable=writable)
        from fixture_dir import service_readable_tmpdir, service_writable_tmpdir

        return service_writable_tmpdir(prefix=prefix) if writable else service_readable_tmpdir(prefix=prefix)

    def scoped_tmpdir(self, prefix: str = "ethos-", writable: bool = True) -> str:
        """Temp dir the SERVER identity may access (path_scope-aware).

        Remote → under the guest user's home (non-admin identities may only
        use own home + /mnt + /media; guest /tmp is filtered out, #106).
        Local → host /tmp via tmpdir() (self-spawn runs as the test user).
        """
        if self.remote is not None:
            return self.remote.home_tmpdir(prefix=prefix, writable=writable)
        return self.tmpdir(prefix=prefix, writable=writable)

    def clear_special_bits(self, *paths: str) -> None:
        """Remove setgid/sticky from guest-created directories (#106).

        The QA guest creates every directory under a user home with mode
        3777 (setgid+sticky, applied at mkdir time). Sticky makes the
        service user's unlink of test-owned fixture files fail with EPERM
        (gallery trash), so fixture dirs need the special bits cleared.
        Verified stable — nothing re-applies them. No-op in local mode.
        """
        if self.remote is None or not paths:
            return
        self.remote.run("chmod 0777,g-s " + " ".join(shlex.quote(p) for p in paths))

    def mkdir_p(self, path: str) -> None:
        if self.remote is not None:
            self.remote.mkdir_p(path)
        else:
            Path(path).mkdir(parents=True, exist_ok=True)

    def write(self, path: str, content: str) -> None:
        if self.remote is not None:
            self.remote.write_file(path, content)
        else:
            Path(path).write_text(content)

    def write_bytes(self, path: str, content: bytes) -> None:
        if self.remote is not None:
            self.remote.write_bytes(path, content)
        else:
            Path(path).write_bytes(content)

    def read_bytes(self, path: str) -> bytes:
        if self.remote is not None:
            return self.remote.read_bytes(path)
        return Path(path).read_bytes()

    def append(self, path: str, content: str) -> None:
        if self.remote is not None:
            self.remote.append_file(path, content)
        else:
            with open(path, "a") as fh:
                fh.write(content)

    def chmod(self, path: str, mode: int) -> None:
        if self.remote is not None:
            self.remote.chmod(path, mode)
        else:
            os.chmod(path, mode)

    def exists(self, path: str) -> bool:
        if self.remote is not None:
            return self.remote.exists(path)
        return os.path.exists(path)

    def isdir(self, path: str) -> bool:
        if self.remote is not None:
            return self.remote.isdir(path)
        return os.path.isdir(path)

    def rmtree(self, path: str) -> None:
        if self.remote is not None:
            self.remote.rmtree(path)
        else:
            shutil.rmtree(path, ignore_errors=True)

    def remove_file(self, path: str) -> None:
        if self.remote is not None:
            self.remote.remove_file(path)
        else:
            try:
                os.remove(path)
            except OSError:
                pass  # cleanup must never mask test results (mirrors rmtree)

    # Convenience for tests that build archives in memory then drop them in place.
    def write_temp(self, prefix: str, name: str, content: bytes) -> str:
        d = self.tmpdir(prefix=prefix)
        path = os.path.join(d, name)
        self.write_bytes(path, content)
        return path
