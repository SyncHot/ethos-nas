#!/usr/bin/env python3
"""Behavioural guard for the `scripts/ethos-release publish` preflight (#114).

Incident 2026-12-15: an external reset dropped the previous index commit from
local master; the next publish rebuilt releases/index.json from the stale tree
and silently lost a released entry. The preflight must refuse such checkouts.

This test builds throwaway repos in a temp dir (bare origin + work clone),
generates an ephemeral Ed25519 signing key, and exercises four scenarios:

  1. diverged HEAD (origin has a commit local lacks)   -> refuse, index untouched
  2. stale tree index (entry dropped by a later commit) -> refuse, list the version
  3. healthy checkout                                   -> publish proceeds + verify OK
  4. no remote branch                                   -> warn + proceed

Run:
    .venv/bin/python tests/test_release_preflight.py
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE_SCRIPT = ROOT / "scripts" / "ethos-release"

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:  # pragma: no cover - cryptography is a core dependency
    print("ERROR: the 'cryptography' package is required (pip install -r requirements.txt)", file=sys.stderr)
    raise SystemExit(2)

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30)


def _make_key(tmp: Path) -> tuple[Path, str]:
    """Write an ephemeral Ed25519 private key; return (key_path, pubkey_b64)."""
    key = Ed25519PrivateKey.generate()
    key_path = tmp / "test-key.b64"
    key_path.write_text(base64.b64encode(key.private_bytes_raw()).decode() + "\n")
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return key_path, base64.b64encode(pub).decode()


def _write_index(path: Path, releases: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "schema": 1,
        "generated_at": "2026-12-15T00:00:00+00:00",
        "latest": releases[0] if releases else {},
        "releases": releases,
    }
    path.write_text(json.dumps(data, indent=2) + "\n")


def _sandbox(tmp: Path, name: str, pubkey_b64: str, version: str = "9.9.8") -> dict:
    """Bare origin + work repo with one committed baseline release entry."""
    base = tmp / name
    bare = base / "origin.git"
    work = base / "work"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git(base, "init", "--bare", "-b", "master", str(bare))
    work.mkdir()
    _git(work, "init", "-b", "master")
    _git(work, "config", "user.email", "test@ethos.local")
    _git(work, "config", "user.name", "EthOS Test")
    _git(work, "remote", "add", "origin", str(bare))

    (work / "scripts").mkdir()
    shutil.copy(RELEASE_SCRIPT, work / "scripts" / "ethos-release")
    (work / "backend").mkdir()
    (work / "backend" / "config.py").write_text(f'APP_VERSION = "{version}"\nRELEASE_PUBKEY_B64 = "{pubkey_b64}"\n')
    _write_index(
        work / "releases" / "index.json",
        [
            {
                "version": version,
                "git_sha": "aaaaaaa",
                "git_sha_full": "a" * 40,
                "build": 1,
                "released_at": "2026-12-15T00:00:00+00:00",
                "notes": "baseline",
            }
        ],
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "baseline")
    return {"base": base, "bare": bare, "work": work, "key": tmp / "test-key.b64"}


def _publish(box: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(box["work"] / "scripts" / "ethos-release"),
            "publish",
            "--notes",
            "preflight test",
            "--key",
            str(box["key"]),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(box["work"]),
    )


def _index_versions(box: dict) -> list[str]:
    data = json.loads((box["work"] / "releases" / "index.json").read_text())
    return [r.get("version") for r in data.get("releases", [])]


def main() -> int:
    if not RELEASE_SCRIPT.is_file():
        check("scripts/ethos-release exists", False, str(RELEASE_SCRIPT))
        return 1

    with tempfile.TemporaryDirectory(prefix="ethos-release-preflight-") as td:
        tmp = Path(td)
        key_path, pubkey_b64 = _make_key(tmp)

        # --- scenario 1: diverged HEAD (the 2026-12-15 incident shape) -------
        print("[1] diverged HEAD — origin has a commit local lacks")
        box = _sandbox(tmp, "diverged", pubkey_b64)
        work = box["work"]
        _git(work, "push", "-u", "origin", "master")
        # another clone advances origin/master beyond our baseline
        clone2 = tmp / "diverged" / "clone2"
        subprocess.run(
            ["git", "clone", str(box["bare"]), str(clone2)], capture_output=True, text=True, timeout=30, check=True
        )
        _git(clone2, "config", "user.email", "test@ethos.local")
        _git(clone2, "config", "user.name", "EthOS Test")
        (clone2 / "README-diverged").write_text("diverged commit\n")
        _git(clone2, "add", "-A")
        _git(clone2, "commit", "-m", "origin-only change")
        _git(clone2, "push", "origin", "master")
        # local meanwhile adds its own commit on top of the baseline
        (work / "backend" / "config.py").write_text('APP_VERSION = "9.9.9"\nRELEASE_PUBKEY_B64 = "%s"\n' % pubkey_b64)
        _git(work, "add", "-A")
        _git(work, "commit", "-m", "local bump")
        index_before = (work / "releases" / "index.json").read_bytes()

        result = _publish(box)
        check(
            "diverged: publish refuses (non-zero exit)",
            result.returncode != 0,
            f"exit={result.returncode} stdout={result.stdout[:120]!r}",
        )
        check(
            "diverged: message names origin/master",
            "does not contain origin/master" in result.stderr,
            result.stderr[:200],
        )
        check("diverged: index left untouched", (work / "releases" / "index.json").read_bytes() == index_before)

        # --- scenario 2: stale tree index ------------------------------------
        print("[2] stale tree index — a later commit dropped a released entry")
        box = _sandbox(tmp, "stale", pubkey_b64)
        work = box["work"]
        _git(work, "push", "-u", "origin", "master")
        # origin/master stays at the baseline; local commits an index that lost v9.9.8
        _write_index(work / "releases" / "index.json", [])
        _git(work, "add", "-A")
        _git(work, "commit", "-m", "bad merge: dropped release entry")
        index_before = (work / "releases" / "index.json").read_bytes()

        result = _publish(box)
        check(
            "stale: publish refuses (non-zero exit)",
            result.returncode != 0,
            f"exit={result.returncode} stdout={result.stdout[:120]!r}",
        )
        check("stale: message says STALE", "STALE" in result.stderr, result.stderr[:200])
        check("stale: message lists the missing version", "9.9.8" in result.stderr, result.stderr[:200])
        check("stale: index left untouched", (work / "releases" / "index.json").read_bytes() == index_before)

        # --- scenario 3: healthy checkout ------------------------------------
        print("[3] healthy checkout — publish proceeds and verifies")
        box = _sandbox(tmp, "healthy", pubkey_b64)
        work = box["work"]
        _git(work, "push", "-u", "origin", "master")
        (work / "backend" / "config.py").write_text('APP_VERSION = "9.9.9"\nRELEASE_PUBKEY_B64 = "%s"\n' % pubkey_b64)
        _git(work, "add", "-A")
        _git(work, "commit", "-m", "bump 9.9.9")

        result = _publish(box)
        check(
            "healthy: publish succeeds (exit 0)",
            result.returncode == 0,
            f"exit={result.returncode} stderr={result.stderr[:200]}",
        )
        versions = _index_versions(box) if (work / "releases" / "index.json").is_file() else []
        check(
            "healthy: index keeps the old entry and adds the new one",
            versions == ["9.9.9", "9.9.8"],
            f"versions={versions}",
        )
        check("healthy: signature file written", (work / "releases" / "index.json.sig").is_file())
        verify = subprocess.run(
            [sys.executable, str(work / "scripts" / "ethos-release"), "verify"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(work),
        )
        check(
            "healthy: verify passes with the ephemeral key",
            verify.returncode == 0 and "signature valid" in verify.stdout,
            f"exit={verify.returncode} out={verify.stdout[:120]!r} err={verify.stderr[:120]!r}",
        )

        # --- scenario 4: no remote branch ------------------------------------
        print("[4] no remote branch — warn and proceed")
        box = _sandbox(tmp, "noremote", pubkey_b64)
        # origin exists but master was never pushed -> fetch fails, tracking ref absent
        result = _publish(box)
        check(
            "noremote: publish proceeds (exit 0)",
            result.returncode == 0,
            f"exit={result.returncode} stderr={result.stderr[:200]}",
        )
        check("noremote: warns about the missing remote state", "warning" in result.stderr.lower(), result.stderr[:200])
        versions = _index_versions(box) if (box["work"] / "releases" / "index.json").is_file() else []
        check(
            "noremote: index written with baseline + new entry", versions == ["9.9.8", "9.9.8"], f"versions={versions}"
        )

    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    print("ALL PASS — release publish preflight guards hold")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
