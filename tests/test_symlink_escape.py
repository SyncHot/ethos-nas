#!/usr/bin/env python3
"""Regression tests for symlink escape protection in zip/copy/extract.

Run:
    .venv/bin/python tests/test_symlink_escape.py
"""

import os
import sys
import tempfile
import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_DATA_DIR = tempfile.mkdtemp(prefix="ethos-symlink-test-")
os.environ["ETHOS_DATA_DIR"] = _DATA_DIR

from backend.services.files_service import _create_zip_archive_sync, _remove_escaping_symlinks, _copy_worker

_results = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main():
    try:
        # Setup: create a file outside scope and a symlink inside scope pointing to it
        outside_dir = tempfile.mkdtemp(prefix="ethos-outside-")
        inside_dir = tempfile.mkdtemp(prefix="ethos-inside-")
        secret_path = os.path.join(outside_dir, "secret.txt")
        with open(secret_path, "w") as f:
            f.write("TOP SECRET")

        symlink_path = os.path.join(inside_dir, "link.txt")
        os.symlink(secret_path, symlink_path)

        # Create a regular file inside
        regular_path = os.path.join(inside_dir, "regular.txt")
        with open(regular_path, "w") as f:
            f.write("public")

        # Test zip creation skips symlink
        out_zip = os.path.join(_DATA_DIR, "test.zip")
        result = _create_zip_archive_sync([inside_dir], out_zip)
        # Verify archive contains regular file but not secret content
        with zipfile.ZipFile(out_zip) as zf:
            names = zf.namelist()
            # Should contain regular.txt
            has_regular = any("regular.txt" in n for n in names)
            # Should not contain link.txt (symlink skipped)
            has_link = any("link.txt" in n for n in names)
            # Extract regular file and check content
            content = zf.read([n for n in names if "regular.txt" in n][0]).decode() if has_regular else ""
            regular_ok = content == "public"
        check("zip skips symlink", has_regular and not has_link, f"names={names}")
        check("zip regular content correct", regular_ok, f"content={content}")

        # Test copy worker skips symlink source
        copy_dest = tempfile.mkdtemp(prefix="ethos-copy-dest-")
        op = {
            "dest_dir": copy_dest,
            "sources": [symlink_path],
            "index": 0,
            "current": None,
            "bytes_total": 0,
            "bytes_done": 0,
            "succeeded": 0,
            "failed": 0,
            "details": [],
            "cancel_requested": False,
            "action": "copy",
        }
        _copy_worker(op)
        skipped = any(d.get("status") == "skipped_symlink" for d in op["details"])
        check("copy worker skips symlink source", skipped and op["failed"] == 1, f"details={op['details']}")
        shutil.rmtree(copy_dest, ignore_errors=True)

        # Test copy skips symlink? We test _remove_escaping_symlinks
        # Create a fake extracted tree with escaping symlink
        extract_root = tempfile.mkdtemp(prefix="ethos-extract-")
        # Create a real file outside
        outside_target = os.path.join(outside_dir, "outside.txt")
        with open(outside_target, "w") as f:
            f.write("outside")
        # Create symlink inside extract root pointing outside
        esc_link = os.path.join(extract_root, "esc_link.txt")
        os.symlink(outside_target, esc_link)
        # Also create a good file
        good_file = os.path.join(extract_root, "good.txt")
        with open(good_file, "w") as f:
            f.write("good")

        # Before cleaning, link exists
        before_exists = os.path.islink(esc_link)
        _remove_escaping_symlinks(extract_root)
        after_exists = os.path.lexists(esc_link)
        check(
            "escaping symlink removed",
            before_exists and not after_exists,
            f"before={before_exists}, after={after_exists}",
        )
        check("good file preserved", os.path.isfile(good_file) and open(good_file).read() == "good")

        # Cleanup
        shutil.rmtree(outside_dir, ignore_errors=True)
        shutil.rmtree(inside_dir, ignore_errors=True)
        shutil.rmtree(extract_root, ignore_errors=True)

    finally:
        shutil.rmtree(_DATA_DIR, ignore_errors=True)

    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
