#!/usr/bin/env python3
"""Content search service tests.

Run: .venv/bin/python tests/test_content_search.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import content_index_service, path_scope
from backend.config import settings

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main():
    # Use a temp data dir to avoid polluting real DB
    tmp_data = Path(tempfile.mkdtemp(prefix="ethos-content-test-"))
    orig_data_dir = settings.DATA_DIR
    settings.DATA_DIR = tmp_data
    tmp_root = Path(tempfile.mkdtemp(prefix="ethos-content-root-"))
    try:
        # create sample files
        (tmp_root / "a.txt").write_text("The quick brown fox jumps over the lazy dog")
        (tmp_root / "b.md").write_text("# Title\nSome content about cats and dogs")
        (tmp_root / "sub").mkdir()
        (tmp_root / "sub" / "c.txt").write_text("Lorem ipsum dolor sit amet, consectetur")
        # create many files for 1k test
        many_dir = tmp_root / "many"
        many_dir.mkdir()
        for i in range(1000):
            (many_dir / f"file_{i}.txt").write_text(f"content number {i} with unique word word{i}")

        # index
        with path_scope.system_scope(username="system", role="admin"):
            indexed = content_index_service.index_path(str(tmp_root), limit=2000)
            check("indexed >= 1003", indexed >= 1003, f"indexed={indexed}")

            # search
            results = content_index_service.search_content("quick", [str(tmp_root)], limit=10)
            names = [r["path"] for r in results]
            check("finds quick in a.txt", any("a.txt" in p for p in names), str(names))

            results = content_index_service.search_content("cats", [str(tmp_root)], limit=10)
            check("finds cats in b.md", any("b.md" in r["path"] for r in results), str([r["path"] for r in results]))

            # snippet contains query
            if results:
                snippet = results[0]["snippet"].lower()
                check("snippet contains query", "cats" in snippet, snippet[:100])

            # unique word search
            results = content_index_service.search_content("word999", [str(tmp_root)], limit=5)
            check(
                "finds unique word",
                len(results) == 1 and "file_999.txt" in results[0]["path"],
                str([r["path"] for r in results]),
            )

            # reindex after change
            a_path = tmp_root / "a.txt"
            old_mtime = a_path.stat().st_mtime
            # modify file
            a_path.write_text("modified content with NEWWORD")
            # wait a bit
            import time

            time.sleep(0.1)
            os.utime(a_path, (time.time(), time.time()))
            # reindex
            content_index_service.index_path(str(tmp_root), limit=2000)
            results = content_index_service.search_content("NEWWORD", [str(tmp_root)], limit=5)
            check(
                "reindex picks up change", any("a.txt" in r["path"] for r in results), str([r["path"] for r in results])
            )

            # OCR degrade gracefully (no tesseract)
            # Just ensure search still works
            results = content_index_service.search_content("content", [str(tmp_root)], limit=5)
            check("search works without OCR", len(results) > 0)

        print()
        if FAILURES:
            print(f"{len(FAILURES)} check(s) failed")
            return 1
        print("All content search checks passed")
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
        shutil.rmtree(tmp_data, ignore_errors=True)
        settings.DATA_DIR = orig_data_dir


if __name__ == "__main__":
    sys.exit(main())
