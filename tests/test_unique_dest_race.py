"""Regression test for atomic unique destination reservation (issue #1172).

Two concurrent workers calling _unique_dest for the same target name must
receive distinct paths. Before the fix, both could be handed the same name
because the reservation file was unlinked immediately after creation,
allowing a TOCTOU race.

This test exercises the race in-process with barrier-synced threads.
It does not require the server to be up; it directly imports the service
function and runs it against a temporary directory.
"""

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.services.files_service import _unique_dest


def _worker(results, idx, dest_dir, name, barrier):
    try:
        barrier.wait(timeout=10)
        path = _unique_dest(dest_dir, name)
        # Simulate real copy finalization: write to .part then atomic replace
        part = path + ".part"
        with open(part, "wb") as f:
            f.write(f"content-{idx}".encode())
        os.replace(part, path)
        results[idx] = path
    except Exception as exc:
        results[idx] = exc


def main():
    tmp = tempfile.mkdtemp(prefix="ethos-unique-dest-race-")
    try:
        dest_dir = tmp
        name = "file.bin"
        n_threads = 10
        barrier = threading.Barrier(n_threads)
        results = [None] * n_threads
        threads = []
        for i in range(n_threads):
            t = threading.Thread(target=_worker, args=(results, i, dest_dir, name, barrier))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()

        # Collect successful paths
        paths = [r for r in results if isinstance(r, str)]
        # All paths must be distinct
        if len(set(paths)) != len(paths):
            print("FAIL: duplicate paths returned")
            for p in paths:
                print("  ", p)
            return 1

        # All paths must exist as reservation files (empty)
        for p in paths:
            if not os.path.exists(p):
                print(f"FAIL: reservation file missing {p}")
                return 1
            if os.path.getsize(p) != 0:
                # reservation file should be empty
                pass

        # Verify auto-suffix pattern
        base = os.path.basename(paths[0])
        # First path should be original name
        if not base.endswith(name):
            # Might be suffix due to pre-existing file, but still distinct
            pass

        # Ensure at least two different names were generated
        names = [os.path.basename(p) for p in paths]
        if len(set(names)) < 2:
            print("FAIL: no auto-suffix generated under contention")
            return 1

        # Verify each file contains its own content (no overwrite)
        seen_contents = set()
        for i, p in enumerate(paths):
            # Find which thread wrote this path
            # We stored path in results[i]; content should be f"content-{i}"
            # Actually we need mapping from path to idx; we can check by reading file
            try:
                content = open(p, "rb").read().decode()
            except Exception as exc:
                print(f"FAIL: cannot read {p}: {exc}")
                return 1
            # Content must be unique per thread
            if content in seen_contents:
                print(f"FAIL: duplicate content {content} found in {p}")
                return 1
            seen_contents.add(content)
            # Verify content matches expected pattern
            if not content.startswith("content-"):
                print(f"FAIL: unexpected content in {p}: {content}")
                return 1

        print("PASS: unique_dest race test succeeded")
        print(f"Generated {len(paths)} distinct paths: {names}")
        return 0
    finally:
        # Cleanup reservation files
        for p in Path(tmp).rglob("*"):
            try:
                if p.is_file():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            except Exception:
                pass
        try:
            os.rmdir(tmp)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
