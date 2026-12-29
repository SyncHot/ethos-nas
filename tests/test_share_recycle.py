"""Tests for per-share recycle bin."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.config import settings
from backend.services import share_recycle

def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def main():
    tmp = Path(tempfile.mkdtemp(prefix="ethos-share-recycle-"))
    original_data_dir = settings.DATA_DIR
    try:
        settings.DATA_DIR = tmp
        # Mock shares_service.get_shares
        original_get_shares = share_recycle.shares_service.get_shares
        def mock_get_shares():
            return [{"name": "testshare", "path": str(tmp / "share_root")}]
        share_recycle.shares_service.get_shares = mock_get_shares

        share_path = tmp / "share_root"
        share_path.mkdir(parents=True, exist_ok=True)
        # create a file inside share
        src_dir = share_path / "folder"
        src_dir.mkdir(parents=True, exist_ok=True)
        test_file = src_dir / "file.txt"
        test_file.write_text("hello")

        # move to recycle
        res = share_recycle.move_to_share_recycle(str(test_file), "testshare")
        check("move returns name", res["name"] == "file.txt", str(res))
        recycle_file = share_path / ".recycle" / "file.txt"
        check("file moved to recycle", recycle_file.is_file(), str(recycle_file))
        check("source removed", not test_file.exists())

        # list
        lst = share_recycle.list_items("testshare")
        check("list contains item", lst["total"] == 1, str(lst))

        # restore
        rest = share_recycle.restore_from_recycle("testshare", "file.txt")
        check("restore ok", rest["ok"] is True, str(rest))
        check("file restored", test_file.exists(), str(test_file))

        # retention sweep
        # move again
        test_file2 = src_dir / "old.txt"
        test_file2.write_text("old")
        share_recycle.move_to_share_recycle(str(test_file2), "testshare")
        old_recycle = share_path / ".recycle" / "old.txt"
        os.utime(old_recycle, (0, 0))
        swept = share_recycle.sweep_retention("testshare", 1)  # 1 sec age
        check("retention removed old", not old_recycle.exists(), str(swept))

        # empty
        a_path = src_dir / "a.txt"
        a_path.write_text("a")
        share_recycle.move_to_share_recycle(str(a_path), "testshare")
        cnt, fail = share_recycle.empty("testshare")
        check("empty removed items", cnt >= 1, f"{cnt},{fail}")

    finally:
        settings.DATA_DIR = original_data_dir
        shutil.rmtree(tmp, ignore_errors=True)
    print("Done")

if __name__ == "__main__":
    main()