#!/usr/bin/env python3
"""ethos-pack auto — the catalog release ritual (#906).

Clients (Package Center, including nas.myserver.pl) read the signed
`index.json` from GitHub raw, so the catalog has to be built, verified and
pushed to both remotes after every package change. `ethos-pack auto` does that
in one command; this guard covers the happy path, the no-op path and the
guards that stop a half-baked catalog from being published.

Standalone script (no pytest needed), run via ``scripts/ci_fast.sh``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "scripts" / "ethos-pack"
TMP = Path(tempfile.mkdtemp(prefix="ethos-pack-auto-"))

MANIFEST = {
    "id": "demo-pkg",
    "name": "Demo",
    "version": "1.0.0",
    "description": "Demo package",
    "icon": "📦",
    "category": "tools",
    "author": "Test",
    "min_ethos_version": "2.0.0",
    "compose": "docker-compose.yml",
    "changelog": "1.0.0: initial release",
}


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(PACK), *args], capture_output=True, text=True)


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def write_manifest(repo: Path, version: str) -> None:
    manifest = dict(MANIFEST)
    manifest["version"] = version
    manifest["changelog"] = f"{version}: bump"
    (repo / "demo-pkg" / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def main() -> int:
    failures: list[str] = []

    def check(cond: bool, label: str) -> None:
        if not cond:
            failures.append(label)

    try:
        origin = TMP / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        repo = TMP / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git(repo, "config", "user.email", "qa@example.test")
        git(repo, "config", "user.name", "QA")
        pkg = repo / "demo-pkg"
        pkg.mkdir(parents=True)
        (pkg / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: nginx:1.27\n    restart: unless-stopped\n", encoding="utf-8")
        (pkg / "manifest.json").write_text(json.dumps(MANIFEST, indent=2), encoding="utf-8")
        (repo / "README.md").write_text(
            "# Demo catalog\n\n<!-- catalog:start -->\n<!-- catalog:end -->\n", encoding="utf-8")

        keygen = run("keygen", "--out-dir", str(TMP / "keys"))
        check(keygen.returncode == 0 and (TMP / "keys/repo.key").is_file(), f"keygen failed: {keygen.stderr}")
        shutil.copyfile(TMP / "keys/repo.pub", repo / "repo.pub")

        commit_all(repo, "feat(demo-pkg): initial package")
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")

        auto = ["auto", "--repo", str(repo), "--key", str(TMP / "keys/repo.key"),
                "--ticket", "568", "--github-url", str(origin)]

        # Happy path: rebuild, sign, commit, push.
        first = run(*auto)
        check(first.returncode == 0, f"auto failed: {first.stderr.strip() or first.stdout.strip()}")
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        remote_head = git(repo, "rev-parse", "origin/main").stdout.strip()
        check(head == remote_head, "auto must push the catalog commit to origin main")
        check(git(repo, "log", "-1", "--format=%s").stdout.strip()
              == "chore(catalog): rebuild index and README for ticket #568",
              "catalog commit message must carry the ticket number")
        check((repo / "index.json").is_file() and (repo / "index.json.sig").is_file(),
              "auto must write and sign the index")
        verify = run("verify", "--repo", str(repo), "--pub", str(repo / "repo.pub"))
        check(verify.returncode == 0, f"signed catalog must verify: {verify.stderr}")
        check("demo-pkg" in (repo / "README.md").read_text(encoding="utf-8"),
              "auto must refresh the README catalog table")
        check(git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip() == "",
              "auto must leave no unstaged tracked changes")

        # No-op path: nothing changed -> no commit, rc 0.
        second = run(*auto)
        check(second.returncode == 0 and "catalog unchanged" in second.stdout,
              f"second run must report 'catalog unchanged': {second.stdout[-200:]}")
        check(git(repo, "rev-parse", "HEAD").stdout.strip() == head,
              "a no-op auto run must not create a commit (generated_at must not churn)")

        # Version bump -> new catalog commit carrying the new version.
        write_manifest(repo, "1.0.1")
        commit_all(repo, "feat(demo-pkg): bump 1.0.0 -> 1.0.1")
        git(repo, "push", "-q", "origin", "main")
        bumped = run(*auto)
        check(bumped.returncode == 0 and "demo-pkg: 1.0.0 -> 1.0.1" in bumped.stdout,
              f"auto must report the version change: {bumped.stdout[-300:]}")
        index = json.loads((repo / "index.json").read_text(encoding="utf-8"))
        check(index["packages"][0]["version"] == "1.0.1", "index must carry the bumped version")

        # Visibility warning: package files changed without a version bump.
        compose = repo / "demo-pkg" / "docker-compose.yml"
        compose.write_text(compose.read_text(encoding="utf-8").replace("nginx:1.27", "nginx:1.28"),
                           encoding="utf-8")
        commit_all(repo, "fix(demo-pkg): unpinned change without a bump")
        git(repo, "push", "-q", "origin", "main")
        dry = run(*auto, "--dry-run")
        check("without a version bump" in (dry.stderr + dry.stdout),
              "auto must warn when package files change without a version bump")
        check(git(repo, "rev-parse", "HEAD").stdout.strip()
              == git(repo, "rev-parse", "origin/main").stdout.strip()
              and git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip() == "",
              "--dry-run must not build, sign, commit or push anything")
        git(repo, "checkout", "--", ".")

        # Guard: dirty tracked tree.
        (repo / "README.md").write_text("# dirty\n", encoding="utf-8")
        dirty = run(*auto)
        check(dirty.returncode != 0 and "modified" in (dirty.stderr + dirty.stdout),
              f"auto must refuse a dirty tree: {dirty.stderr[-200:]}")
        git(repo, "checkout", "--", "README.md")

        # Guard: HEAD not pushed to origin/main.
        (repo / "docs.txt").write_text("x\n", encoding="utf-8")
        commit_all(repo, "docs: local only")
        behind = run(*auto)
        check(behind.returncode != 0 and "origin/main" in (behind.stderr + behind.stdout),
              f"auto must refuse when HEAD is not origin/main: {behind.stderr[-200:]}")
        git(repo, "reset", "--hard", "origin/main")

        # Guard: wrong branch.
        git(repo, "checkout", "-q", "-b", "feature")
        branch = run(*auto)
        check(branch.returncode != 0 and "expected main" in (branch.stderr + branch.stdout),
              f"auto must refuse a branch other than main: {branch.stderr[-200:]}")
        git(repo, "checkout", "-q", "main")

        # Guard: missing signing key.
        missing_key = run("auto", "--repo", str(repo), "--key", str(TMP / "nope.key"))
        check(missing_key.returncode != 0 and "key" in (missing_key.stderr + missing_key.stdout).lower(),
              "auto must refuse a missing signing key")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

    if failures:
        print(f"\n{len(failures)} check(s) failed:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("ethos-pack auto OK — build/sign/verify/push, no-op path, bump report and guards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
