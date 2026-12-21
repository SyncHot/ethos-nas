#!/usr/bin/env python3
"""Isolated-instance benchmark for PERFORMANCE_FINDINGS.md §7 follow-ups.

Boots (or reuses) a throwaway EthOS instance on ETHOS_BENCH_PORT (default
9002) with an isolated ETHOS_DATA_DIR, seeds a synthetic photo tree, and
measures:

  1. API latency percentiles (p50/p95/p99, QPS) for /api/system/status,
     GET /api/files (directory listing) and /api/gallery/items.
  2. Gallery cold-scan throughput (files/sec) on the synthetic tree.
  3. EXPLAIN QUERY PLAN for the gallery index PK lookup + LIKE prefix scan.
  4. Optional --lcp: frontend LCP (+ approximate INP) via Playwright chromium.

The instance is production-untouched: it binds a non-9000 port and writes
only to the bench data dir. Local measurement only — never gate evidence.

Usage (from the repo root, with .venv active):

    source ~/.config/ethos/test-password.env   # ETHOS_TEST_USER/PASSWORD
    .venv/bin/python scripts/bench_isolated.py [--photos 50000] [--lcp]

Options:
    --port N          bench port (default: $ETHOS_BENCH_PORT or 9002)
    --data-dir PATH   isolated data dir (default: /tmp/ethos-bench-data)
    --photos N        synthetic JPEG count for the scan benchmark (default 50000)
    --requests N      HTTP requests per endpoint (default 300)
    --concurrency N   parallel HTTP clients (default 8)
    --skip-scan       reuse an existing seeded library, skip generation+rescan
    --lcp             also measure frontend LCP/INP with Playwright
    --keep-server     leave the bench instance running when done
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def wait_health(base: str, timeout: float = 90.0) -> bool:
    import urllib.request
    import urllib.error

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(base + "/api/system/status")
            urllib.request.urlopen(req, timeout=2)
            return True  # 200 (unlikely unauthenticated) — treat as up
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return True  # up and enforcing auth
        except OSError:
            pass
        time.sleep(0.5)
    return False


def start_server(port: int, data_dir: Path) -> subprocess.Popen:
    data_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        ETHOS_PORT=str(port),
        ETHOS_DATA_DIR=str(data_dir),
        ETHOS_DEBUG="true",
    )
    try:
        log = open(data_dir / "bench-server.log", "w")
    except OSError as exc:
        raise SystemExit(f"cannot open bench server log in {data_dir}: {exc}") from exc
    proc = subprocess.Popen(
        [
            str(REPO / ".venv/bin/python"),
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(REPO),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return proc


def login(base: str, user: str, password: str) -> str | None:
    """PAM login; returns the JWT or None when credentials are unavailable."""
    import urllib.error
    import urllib.request

    body = json.dumps({"username": user, "password": password}).encode()
    req = urllib.request.Request(
        base + "/api/auth/login",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return None
        raise SystemExit(f"login failed: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise SystemExit(f"login failed: {exc}") from exc
    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise SystemExit(f"login response has no token: {sorted(payload)}")
    return token


def mint_dev_token(username: str = "marcin", role: str = "admin") -> str:
    """Mint a JWT for the *bench* instance only.

    The bench server runs with ETHOS_DEBUG=true and no ETHOS_JWT_SECRET, so it
    uses the dev placeholder secret (config.DEFAULT_JWT_SECRET). This mirrors
    backend.routers.auth._create_token; unregistered names keep their claimed
    role. Never usable against production, which pins a real secret.
    """
    import base64
    import hashlib
    import hmac
    import time as _time
    import uuid

    secret = os.environ.get("ETHOS_JWT_SECRET", "change-this-in-production").encode()

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = b64(
        json.dumps(
            {
                "sub": "bench",
                "username": username,
                "role": role,
                "e": 0,
                "jti": uuid.uuid4().hex,
                "exp": int(_time.time()) + 3600,
                "iat": int(_time.time()),
            }
        ).encode()
    )
    sig = b64(hmac.new(secret, f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def api(base: str, token: str, method: str, path: str, body: dict | None = None):
    import urllib.request

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"API call {method} {path} failed: {exc}") from exc


# ── synthetic photo tree ──────────────────────────────────────────────────────


def _make_jpegs(args: tuple[int, int, str]) -> int:
    """Worker: write `count` tiny valid JPEGs starting at index `start`."""
    start, count, root = args
    from PIL import Image

    img = Image.new("RGB", (64, 64), (start % 255, (start * 7) % 255, 128))
    written = 0
    for i in range(start, start + count):
        sub = Path(root) / f"d{i // 500:03d}"
        sub.mkdir(parents=True, exist_ok=True)
        img.save(sub / f"IMG_{i:06d}.jpg", "JPEG", quality=60)
        written += 1
    return written


def seed_photos(root: Path, count: int) -> None:
    if root.exists():
        import shutil

        try:
            shutil.rmtree(root)
        except OSError as exc:
            raise SystemExit(f"cannot clean seed dir {root}: {exc}") from exc
    root.mkdir(parents=True)
    workers = min(8, max(2, os.cpu_count() or 2))
    per = count // workers
    chunks = [(w * per, per if w < workers - 1 else count - per * (workers - 1), str(root)) for w in range(workers)]
    with multiprocessing.Pool(workers) as pool:
        total = sum(pool.map(_make_jpegs, chunks))
    print(f"seeded {total} JPEGs under {root}", flush=True)


# ── gallery cold scan ─────────────────────────────────────────────────────────


def measure_scan(base: str, token: str, root: Path, timeout: float = 1800.0) -> dict:
    api(base, token, "POST", "/api/gallery/config", {"folders": [str(root)]})
    t0 = time.monotonic()
    deadline = t0 + timeout
    last = None
    while time.monotonic() < deadline:
        time.sleep(0.25)
        st = api(base, token, "GET", "/api/gallery/rescan-status")
        last = st
        if not st.get("scanning"):
            break
    elapsed = time.monotonic() - t0
    added = (last or {}).get("added", 0)
    return {
        "elapsed_s": round(elapsed, 2),
        "added": added,
        "files_per_s": round(added / elapsed, 1) if elapsed > 0 and added else None,
        "dirs_walked": (last or {}).get("dirs_walked"),
    }


# ── API latency percentiles ───────────────────────────────────────────────────


async def _bench_endpoint(base: str, token: str, path: str, n: int, conc: int) -> dict:
    import httpx

    latencies: list[float] = []
    errors = 0
    sem = asyncio.Semaphore(conc)
    client = httpx.AsyncClient(
        base_url=base,
        timeout=30.0,
        headers={"Authorization": f"Bearer {token}"},
        limits=httpx.Limits(max_connections=conc + 4),
    )

    async def one(_: int) -> None:
        nonlocal errors
        async with sem:
            t0 = time.perf_counter()
            try:
                resp = await client.get(path)
                if resp.status_code != 200:
                    errors += 1
                    return
            except httpx.HTTPError:
                errors += 1
                return
            latencies.append((time.perf_counter() - t0) * 1000.0)

    # warm-up (excluded from stats)
    await asyncio.gather(*(one(i) for i in range(min(8, conc))))
    latencies.clear()
    t0 = time.monotonic()
    await asyncio.gather(*(one(i) for i in range(n)))
    wall = time.monotonic() - t0
    await client.aclose()

    latencies.sort()
    if not latencies:
        return {"path": path, "error": f"all {n} requests failed"}

    def pct(p: float) -> float:
        idx = min(len(latencies) - 1, int(p / 100.0 * len(latencies)))
        return round(latencies[idx], 2)

    return {
        "path": path,
        "n": len(latencies),
        "errors": errors,
        "p50_ms": pct(50),
        "p95_ms": pct(95),
        "p99_ms": pct(99),
        "mean_ms": round(sum(latencies) / len(latencies), 2),
        "max_ms": round(latencies[-1], 2),
        "qps": round(len(latencies) / wall, 1),
    }


async def bench_latency(base: str, token: str, files_path: str, n: int, conc: int) -> list[dict]:
    endpoints = [
        "/api/system/status",
        files_path,
        "/api/gallery/items?limit=60&sort=date_desc",
    ]
    results = []
    for ep in endpoints:
        results.append(await _bench_endpoint(base, token, ep, n, conc))
        print(f"  {ep}: {results[-1]}", flush=True)
    return results


# ── EXPLAIN QUERY PLAN ────────────────────────────────────────────────────────


def explain_plans(data_dir: Path) -> list[dict]:
    dbs = sorted(data_dir.glob("users/*/gallery_index.db"))
    out = []
    for db in dbs:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            # Fixed literal queries; all values are bound parameters.
            pk_rows = conn.execute(
                "EXPLAIN QUERY PLAN SELECT path,name FROM media WHERE path=?",
                ("/some/root/x.jpg",),
            ).fetchall()
            out.append(
                {
                    "db": str(db),
                    "query": "PK lookup (path=?)",
                    "plan": [r[-1] for r in pk_rows],
                }
            )
            like_rows = conn.execute(
                "EXPLAIN QUERY PLAN SELECT path,size,mtime,private FROM media WHERE path=? OR path LIKE ?",
                ("/some/root/x.jpg", "/some/root/%"),
            ).fetchall()
            out.append(
                {
                    "db": str(db),
                    "query": "orphan-cleanup combo (path=? OR path LIKE 'root/%')",
                    "plan": [r[-1] for r in like_rows],
                }
            )
            like_only = conn.execute(
                "EXPLAIN QUERY PLAN SELECT path FROM media WHERE path LIKE ?",
                ("/some/root/%",),
            ).fetchall()
            out.append(
                {
                    "db": str(db),
                    "query": "prefix LIKE alone (path LIKE 'root/%')",
                    "plan": [r[-1] for r in like_only],
                }
            )
            idx = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='media'").fetchall()
            out.append(
                {"db": str(db), "query": "indexes on media", "plan": [i[0] for i in idx] or ["(none — PK only)"]}
            )
        finally:
            conn.close()
    return out


# ── frontend LCP / approximate INP ────────────────────────────────────────────


def measure_lcp(base: str, token: str) -> dict:
    from playwright.sync_api import sync_playwright

    result: dict = {}
    init = """
        window.__lcp = 0; window.__inp = 0;
        new PerformanceObserver((l) => {
            for (const e of l.getEntries()) window.__lcp = e.startTime;
        }).observe({type: 'largest-contentful-paint', buffered: true});
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 768})
        page.add_init_script(init)
        t0 = time.monotonic()
        page.goto(base + "/", wait_until="load")
        page.wait_for_load_state("networkidle")
        result["login_page_lcp_ms"] = round(page.evaluate("window.__lcp"), 1)

        # authenticated shell: inject token, reload
        page.evaluate(f"localStorage.setItem('token', {json.dumps(token)})")
        page.evaluate("window.__lcp = 0")
        page.reload(wait_until="load")
        page.wait_for_load_state("networkidle")
        result["shell_lcp_ms"] = round(page.evaluate("window.__lcp"), 1)

        # approximate INP: scripted click, read Event Timing entries
        try:
            page.evaluate("""() => {
                window.__inp = 0;
                new PerformanceObserver((l) => {
                    for (const e of l.getEntries()) {
                        if (e.interactionId && (e.processingEnd - e.startTime) > window.__inp)
                            window.__inp = e.processingEnd - e.startTime;
                    }
                }).observe({type: 'event', durationThreshold: 16, buffered: true});
            }""")
            btn = page.locator("button, .ui-app-icon, a").first
            if btn.count():
                btn.click()
                page.wait_for_timeout(500)
                result["inp_approx_ms"] = round(page.evaluate("window.__inp"), 1)
        except Exception as exc:  # noqa: BLE001 — measurement must not crash the run
            result["inp_approx_ms"] = f"not measured ({exc.__class__.__name__})"
        browser.close()
    result["note"] = "headless chromium; INP approximated from Event Timing after one scripted click"
    return result


# ── main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("ETHOS_BENCH_PORT", "9002")))
    ap.add_argument("--data-dir", default="/tmp/ethos-bench-data")
    ap.add_argument("--photos", type=int, default=50_000)
    ap.add_argument("--requests", type=int, default=300)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--skip-scan", action="store_true")
    ap.add_argument("--lcp", action="store_true")
    ap.add_argument("--keep-server", action="store_true")
    args = ap.parse_args()

    user = os.environ.get("ETHOS_TEST_USER", "marcin")
    password = os.environ.get("ETHOS_TEST_PASSWORD", "")

    base = f"http://127.0.0.1:{args.port}"
    data_dir = Path(args.data_dir)
    started = None
    if port_free(args.port):
        print(f"starting bench instance on :{args.port} (data: {data_dir}) …", flush=True)
        started = start_server(args.port, data_dir)
        if not wait_health(base):
            raise SystemExit("bench instance did not become healthy in 90 s")
    else:
        print(f"reusing existing instance on :{args.port}", flush=True)

    token = login(base, user, password) if password else None
    if token:
        print(f"logged in via PAM as {user}", flush=True)
    else:
        token = mint_dev_token(user)
        print(
            "no usable PAM credentials — minted a dev JWT for the bench instance "
            "(debug placeholder secret; never valid against production)",
            flush=True,
        )

    report: dict = {
        "date": time.strftime("%Y-%m-%d %H:%M %z"),
        "port": args.port,
        "data_dir": str(data_dir),
    }

    seed_root = Path.home() / "ethos-bench-photos"
    if not args.skip_scan:
        t0 = time.monotonic()
        seed_photos(seed_root, args.photos)
        report["seed_s"] = round(time.monotonic() - t0, 1)
        report["scan"] = measure_scan(base, token, seed_root)
    else:
        report["scan"] = "skipped (--skip-scan)"

    files_path = "/api/files?path=" + str(Path.home()) + "&limit=60"
    print("latency benchmarks …", flush=True)
    report["latency"] = asyncio.run(bench_latency(base, token, files_path, args.requests, args.concurrency))

    print("EXPLAIN QUERY PLAN …", flush=True)
    report["explain_query_plan"] = explain_plans(data_dir)

    if args.lcp:
        print("frontend LCP/INP …", flush=True)
        try:
            report["frontend"] = measure_lcp(base, token)
        except Exception as exc:  # noqa: BLE001
            report["frontend"] = f"not measured ({exc.__class__.__name__}: {exc})"

    print("\n=== RESULTS ===")
    print(json.dumps(report, indent=2))
    out = Path("/tmp/ethos-bench-results.json")
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"\nsaved → {out}")

    if started and not args.keep_server:
        started.terminate()
        try:
            started.wait(timeout=10)
        except subprocess.TimeoutExpired:
            started.kill()


if __name__ == "__main__":
    main()
