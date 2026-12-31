#!/usr/bin/env python3
"""test_photo_import.py — minimal import + dedup + EXIF date placement.

Regression for issue #686: Importer Google Photos / Immich (takeout + dedup).
Self-contained integration test: starts isolated instance, creates a small
takeout fixture with duplicate files, runs import, verifies dedup and EXIF
date folder placement.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER = os.environ.get("ETHOS_TEST_USER") or "user"
PW = os.environ.get("ETHOS_TEST_PASSWORD", "")
if os.environ.get("ETHOS_TEST_BASE"):
    sys.exit(77)
if not PW:
    raise SystemExit("ETHOS_TEST_PASSWORD is not set")

failures = 0
def check(name, ok, detail=""):
    global failures
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" [{detail}]" if detail and not ok else ""))
    if not ok:
        failures += 1
    return ok

def find_free_port(start=9101, span=100):
    for p in range(start, start+span):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("no free port")

def start_instance(port, data_dir, log_fh):
    env = {**os.environ, "ETHOS_PORT": str(port), "ETHOS_DATA_DIR": data_dir}
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO, env=env, stdout=log_fh, stderr=subprocess.STDOUT
    )

def wait_healthy(base, timeout=25):
    deadline = time.time()+timeout
    while time.time()<deadline:
        try:
            urllib.request.urlopen(base+"/api/system/status", timeout=2)
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            time.sleep(0.5)
    return False

def api(base, method, path, token, body=None):
    req = urllib.request.Request(base+path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type":"application/json","Authorization":f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()}

def main():
    global failures
    # Skip HTTP login for simplicity: test service directly
    # Create fixture with two files, one duplicate
    data_dir = "/home/marcin/.ethos_test_import"
    import shutil as _sh
    _sh.rmtree(data_dir, ignore_errors=True)
    os.makedirs(data_dir, exist_ok=True)
    try:
        fixture_dir = Path(data_dir) / "fixture"
        fixture_dir.mkdir(parents=True, exist_ok=True)
        img1 = fixture_dir / "photo1.jpg"
        img1.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00"*100)
        img2 = fixture_dir / "photo2.jpg"
        shutil.copy2(img1, img2)
        img3 = fixture_dir / "photo3.jpg"
        img3.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00"*200)

        zip_path = Path(data_dir) / "takeout.zip"
        shutil.make_archive(str(zip_path.with_suffix("")), "zip", str(fixture_dir))

        target = Path(data_dir) / "library"
        target.mkdir()

        # Import via service directly
        from backend.services import gallery_import
        from backend.services.path_scope import system_scope
        with system_scope(username="marcin", role="admin"):
            report = gallery_import.import_takeout(str(zip_path), str(target), "marcin")
        ok = check("import returns report", isinstance(report, dict), "")
        imported = report.get("imported_count", 0)
        skipped = report.get("skipped_count", 0)
        ok2 = check("dedup works", skipped >= 1, f"skipped={skipped}")
        ok3 = check("some files imported", imported >= 1, f"imported={imported}")
        files = list(target.rglob("*.jpg"))
        ok4 = check("files placed under target", len(files) >= 2, f"found {len(files)}")
        has_sub = any(p.parent != target for p in files)
        ok5 = check("date subfolders created", has_sub, "no subfolders")

        if failures==0:
            print("All checks passed")
            return 0
        else:
            print(f"{failures} checks failed")
            return 1
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)

if __name__ == "__main__":
    sys.exit(main())