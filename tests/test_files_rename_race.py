"""Regression test — atomic no-replace rename (issue #461).

PUT /api/files/rename used to check ``os.path.lexists(new_path)`` and only
then call ``os.rename`` — a TOCTOU race: two concurrent renames to the same
target could both pass the check, and POSIX rename silently overwrites, so one
file is lost. The fix makes the no-overwrite guarantee atomic
(renameat2 RENAME_NOREPLACE, per-target lock fallback for filesystems without
support).

Fail-before / pass-after:
  * pre-#461 code has no ``backend.routers.files.rename_no_replace`` at all
    (the import below fails), and the widened-window contrast check in step 4
    shows the old check-then-act pattern losing data under the same
    interleaving;
  * post-fix, concurrent renames of one target always yield exactly one
    success and FileExistsError for the rest — on both the renameat2 path and
    the forced lock fallback — with no data loss, end to end over HTTP too.

Run:  .venv/bin/python tests/test_files_rename_race.py   (server must be up)
      ETHOS_TEST_BASE=http://127.0.0.1:9002 to target an isolated instance.
"""

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)  # run as a script: make `import backend.*` work

from fixture_remote import FixtureBackend  # noqa: E402

BASE = os.environ.get("ETHOS_TEST_BASE", "http://localhost:9000")
USER = os.environ.get("ETHOS_TEST_USER") or os.environ.get("USER") or "user"


def _require_test_password() -> str:
    """Test credentials are never committed — export ETHOS_TEST_PASSWORD."""
    pw = os.environ.get("ETHOS_TEST_PASSWORD", "")
    if not pw:
        raise SystemExit("ETHOS_TEST_PASSWORD is not set (tests carry no default credentials)")
    return pw


PASS = _require_test_password()

# Fixtures for the HTTP part live where the SERVER can see them: guest-side for
# the QA VM (#107), host /tmp for a local isolated instance. The unit checks
# below run in this process only, so they use a plain local tempdir.
FX = FixtureBackend.from_env(BASE, USER, PASS)


def api(method: str, path: str, token: str | None = None, body: dict | None = None):
    """JSON request helper → (status, parsed body or None)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, None


# ── In-process unit checks of the rename helper ──────────────────────────────


def _race_rename(fn, sources: list[str], target: str) -> list[BaseException | None]:
    """Run len(sources) barrier-synced renames of sources[i] → target.

    Returns one result per source: None on success, the exception otherwise.
    The barrier maximises the chance that all renames are in flight at once.
    """
    results: list[BaseException | None] = [None] * len(sources)
    barrier = threading.Barrier(len(sources))

    def worker(i: int):
        try:
            barrier.wait(timeout=10)
            fn(sources[i], target)
        except BaseException as exc:  # noqa: BLE001 — collected per worker
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(sources))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def unit_checks(check) -> None:
    import backend.routers.files as files

    primary = files._RENAMEAT2 is not None
    print(f"  [info] renameat2(RENAME_NOREPLACE) available: {primary}")

    d = tempfile.mkdtemp(prefix="ethos-rename-unit-")
    try:
        a = os.path.join(d, "a.txt")
        b = os.path.join(d, "b.txt")
        with open(a, "w") as f:
            f.write("A")
        with open(b, "w") as f:
            f.write("B")

        print("Step 1: collision raises FileExistsError, nothing is touched")
        try:
            files.rename_no_replace(a, b)
            check("collision → FileExistsError", False, "no exception raised")
        except FileExistsError:
            check("collision → FileExistsError", True)
        except Exception as exc:  # noqa: BLE001
            check("collision → FileExistsError", False, f"{type(exc).__name__}: {exc}")
        check("sources untouched after collision", open(a).read() == "A" and open(b).read() == "B")

        print("Step 2: concurrent renames of one target — exactly one winner")
        for label, force_fallback in (("primary", False), ("fallback", True)):
            saved = files._RENAMEAT2
            if force_fallback:
                files._RENAMEAT2 = None  # simulate a filesystem without NOREPLACE support
            try:
                srcs = []
                for i in range(4):
                    p = os.path.join(d, f"race-{label}-{i}.txt")
                    with open(p, "w") as f:
                        f.write(f"{label}{i}")
                    srcs.append(p)
                target = os.path.join(d, f"race-{label}-target.txt")
                results = _race_rename(files.rename_no_replace, srcs, target)
                wins = [i for i, r in enumerate(results) if r is None]
                losses = [r for r in results if isinstance(r, FileExistsError)]
                check(
                    f"{label}: exactly one winner",
                    len(wins) == 1 and len(losses) == 3,
                    f"results={results}",
                )
                check(f"{label}: target holds the winner's content", os.path.exists(target))
                if len(wins) == 1:
                    check(
                        f"{label}: winner content intact",
                        open(target).read() == f"{label}{wins[0]}",
                    )
                    check(
                        f"{label}: loser sources survive (no data loss)",
                        all(os.path.exists(srcs[i]) for i in range(4) if i != wins[0]),
                    )
                check(
                    f"{label}: fallback lock map drained",
                    not files._rename_locks or not force_fallback,
                    f"leftover locks: {list(files._rename_locks)}",
                )
            finally:
                files._RENAMEAT2 = saved

        print("Step 3: contrast — the pre-#461 pattern loses data under the same race")
        # Reproduce the old check-then-act with a widened window (thread
        # preemption between lexists and rename). Both renames pass the check,
        # the second silently overwrites → the first source's content is lost.
        target = os.path.join(d, "old-target.txt")
        sa = os.path.join(d, "old-a.txt")
        sb = os.path.join(d, "old-b.txt")
        with open(sa, "w") as f:
            f.write("OLD-A")
        with open(sb, "w") as f:
            f.write("OLD-B")

        def old_check_then_act(src: str, tgt: str):
            if os.path.lexists(tgt):
                raise FileExistsError(tgt)
            time.sleep(0.05)  # widened window — what the old code could not rule out
            os.rename(src, tgt)

        results = _race_rename(old_check_then_act, [sa, sb], target)
        # Both renames passing the check means both completed — and since POSIX
        # rename overwrites silently, whichever landed second destroyed the
        # other file's content (which original survives is timing-dependent).
        lost = all(r is None for r in results) and os.path.exists(target)
        check("old pattern demonstrably loses data (bug is real)", lost, f"results={results}")

        # The fixed helper under the same concurrency never loses anything.
        saved = files._RENAMEAT2
        files._RENAMEAT2 = None  # exercise the lock fallback end to end
        try:
            sa2 = os.path.join(d, "new-a.txt")
            sb2 = os.path.join(d, "new-b.txt")
            with open(sa2, "w") as f:
                f.write("NEW-A")
            with open(sb2, "w") as f:
                f.write("NEW-B")
            target2 = os.path.join(d, "new-target.txt")
            results = _race_rename(files.rename_no_replace, [sa2, sb2], target2)
            wins = [i for i, r in enumerate(results) if r is None]
            check(
                "fixed helper: one winner + one FileExistsError",
                len(wins) == 1 and sum(isinstance(r, FileExistsError) for r in results) == 1,
                f"results={results}",
            )
            loser = 1 - wins[0] if wins else None
            check(
                "fixed helper: no data loss",
                loser is not None and os.path.exists([sa2, sb2][loser]) and open(target2).read() in ("NEW-A", "NEW-B"),
            )
        finally:
            files._RENAMEAT2 = saved
    finally:
        import shutil

        shutil.rmtree(d, ignore_errors=True)


# ── End-to-end HTTP check ────────────────────────────────────────────────────


def http_checks(check, token: str) -> None:
    fixture = FX.scoped_tmpdir(prefix="ethos-rename-race-", writable=True)
    try:
        rounds, workers = 6, 4
        for rnd in range(rounds):
            srcs = []
            for i in range(workers):
                p = os.path.join(fixture, f"r{rnd}-s{i}.txt")
                FX.write_bytes(p, f"r{rnd}-w{i}".encode())
                srcs.append(p)
            target_name = f"r{rnd}-target.txt"
            statuses: list[int] = [0] * workers
            barrier = threading.Barrier(workers)

            def worker(i: int):
                try:
                    barrier.wait(timeout=10)
                    status, _ = api("PUT", "/api/files/rename", token, {"path": srcs[i], "new_name": target_name})
                    statuses[i] = status
                except Exception as exc:  # noqa: BLE001
                    print(f"  [FAIL] round {rnd} worker {i} raised: {exc}")
                    statuses[i] = -1

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)

            oks = [i for i, s in enumerate(statuses) if s == 200]
            conflicts = [s for s in statuses if s == 409]
            check(
                f"round {rnd}: exactly one 200, rest 409",
                len(oks) == 1 and len(conflicts) == workers - 1,
                f"statuses={statuses}",
            )
            target = os.path.join(fixture, target_name)
            if len(oks) == 1:
                winner = oks[0]
                check(
                    f"round {rnd}: target holds winner's content",
                    FX.exists(target) and FX.read_bytes(target) == f"r{rnd}-w{winner}".encode(),
                )
                check(
                    f"round {rnd}: loser sources survive (no data loss)",
                    all(FX.exists(srcs[i]) for i in range(workers) if i != winner),
                )
    finally:
        FX.rmtree(fixture)


def main() -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = ""):
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    status, login = api("POST", "/api/auth/login", body={"username": USER, "password": PASS})
    if status != 200 or not login:
        print(f"  [FAIL] login — HTTP {status}")
        return 1
    token = login.get("token") or login.get("access_token")
    check("login", bool(token))
    if not token:
        return 1

    unit_checks(check)
    http_checks(check, token)

    print("=" * 60)
    if failures:
        print(f"FAILED: {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("All rename-race checks passed (#461)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
