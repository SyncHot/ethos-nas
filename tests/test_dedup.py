#!/usr/bin/env python3
"""Duplicate finder API tests.

Boots isolated instance, creates fixture with duplicates, runs scan job,
checks groups, tests hardlink action.

Run:
    .venv/bin/python tests/test_dedup.py
"""

import base64
import hashlib
import hmac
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

ROOT = Path(__file__).resolve().parent.parent
SECRET = "dedup-test-secret"
DATA = Path(tempfile.mkdtemp(prefix="ethos-dedup-"))
FIXTURE = Path(tempfile.mkdtemp(prefix="ethos-dedup-fixture-"))
os.environ.update({
    "ETHOS_DATA_DIR": str(DATA),
    "ETHOS_JWT_SECRET": SECRET,
    "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
    "ETHOS_DISK_CLEAN_SUGGESTION_BUDGET": "3",
    "ETHOS_PART_SWEEP_ROOTS": "",
})

_results = []

def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))

def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")

def _token(role, username):
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(json.dumps({"sub":"1","username":username,"role":role,"exp":int(time.time())+3600,"iat":int(time.time())}).encode())
    sig = _b64(hmac.new(SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"

def _call(base, method, path, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base+path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"{}")
            except ValueError:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except OSError:
        return 0, {}

def _poll(base, path, token, predicate, timeout=30.0, interval=0.15):
    deadline = time.time()+timeout
    payload = {}
    while time.time()<deadline:
        status, payload = _call(base, "GET", path, token)
        if status==200 and predicate(payload):
            return payload
        time.sleep(interval)
    return payload

def main():
    # Fixture with duplicates
    (FIXTURE/"a").mkdir()
    (FIXTURE/"b").mkdir()
    content = b"duplicate content " * 1024
    (FIXTURE/"a"/"file1.bin").write_bytes(content)
    (FIXTURE/"b"/"file2.bin").write_bytes(content)
    (FIXTURE/"a"/"unique.bin").write_bytes(b"unique" * 1024)

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "ETHOS_PORT": str(port)}
    log_path = DATA/"uvicorn.log"
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "backend.main:app", "--host","127.0.0.1","--port",str(port)], cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT, text=True)
    admin = _token("admin","dedup")
    try:
        ready=False
        deadline=time.time()+40
        while time.time()<deadline:
            if proc.poll() is not None: break
            if _call(base,"GET","/api/system/status")[0]==401:
                ready=True; break
            time.sleep(0.3)
        check("instance ready", ready)
        if not ready:
            print(log_path.read_text()[-2000:])
            return 1

        # Start duplicate scan
        status, started = _call(base,"POST","/api/disk-clean/scans",admin,{"path":str(FIXTURE),"mode":"duplicates","limit":1024})
        job_id = started.get("job_id","")
        check("duplicate scan accepted", status==200 and bool(job_id), str(started))
        job = _poll(base,f"/api/disk-clean/scans/{job_id}",admin,lambda p: p.get("state")!="running", timeout=60)
        check("duplicate scan finished", job.get("state")=="done", str(job.get("state")))
        groups = job.get("result",{}).get("groups",[])
        check("duplicate groups found", len(groups)>=1, f"groups={len(groups)}")
        if groups:
            g = groups[0]
            files = g.get("files",[])
            check("group has at least 2 files", len(files)>=2, str(len(files)))
            # Hardlink action
            paths = [f["path"] for f in files]
            keep = paths[0]
            status2, resp = _call(base,"POST","/api/disk-clean/duplicates/resolve",admin,{"paths":paths,"action":"hardlink","keep_path":keep})
            check("hardlink resolve accepted", status2==200, str(resp))
            # Verify inodes same
            inodes = []
            for p in paths:
                try:
                    st = os.stat(p)
                    inodes.append(st.st_ino)
                except OSError:
                    inodes.append(None)
            same = len(set(inodes))==1
            check("hardlink made same inode", same, f"inodes={inodes}")
        # Cancel test
        status_c, started_c = _call(base,"POST","/api/disk-clean/scans",admin,{"path":"/usr","mode":"duplicates","limit":1})
        cancel_id = started_c.get("job_id","")
        _call(base,"POST",f"/api/disk-clean/scans/{cancel_id}/cancel",admin,{})
        cancelled = _poll(base,f"/api/disk-clean/scans/{cancel_id}",admin,lambda p: p.get("state")!="running", timeout=30)
        check("cancel settles", cancelled.get("state") in ("cancelled","done"), str(cancelled.get("state")))
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except subprocess.TimeoutExpired: proc.kill()
        log_file.close()
        shutil.rmtree(DATA, ignore_errors=True)
        shutil.rmtree(FIXTURE, ignore_errors=True)

    failed=[n for n,o,_ in _results if not o]
    print(f"\n{len(_results)-len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    return 0

if __name__=="__main__":
    sys.exit(main())