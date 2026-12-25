#!/usr/bin/env python3
"""Atomic read-modify-write regression tests for #497.

Four store paths used a racy ``load → mutate → save`` sequence instead of the
atomic :meth:`json_store.Store.update` (lock held across load+mutate+write):

  F1  ``services/file_undo.record_undo`` / ``pop_undo``
  F2  ``services/download_config.qb_get_api_key``
  F3  ``routers/terminal.record_paste`` / ``sweep_pastes``
  F4  ``services/photos_ml_service.cache_tags``

Each concurrency check wraps the store's ``load`` with a short sleep. That
sleep widens the old race window deterministically (every thread loads the
same snapshot before any save lands), while the fixed code holds the store's
RLock across load+mutate+write inside ``update()``, so threads serialise and
the check passes. Functional checks below pin the preserved behaviour: trim
caps, TTL sweep, eviction order.

Self-cleaning: state lives in a temp DATA_DIR removed at the end.

Run:  .venv/bin/python tests/test_store_atomic_rmw.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate state before any backend import resolves settings.DATA_DIR.
_OWN_DATA = not os.environ.get("ETHOS_DATA_DIR")
if _OWN_DATA:
    os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-test-rmw-")

from backend.routers import terminal  # noqa: E402
from backend.services import download_config, file_undo, photos_ml_service  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _slow_load(store, delay=0.15):
    """Shadow ``store.load`` with a sleeping variant (instance attribute).

    Pre-fix call sites load *outside* any lock, so the sleep makes every
    racing thread read the same snapshot — the lost-update window becomes
    deterministic. Post-fix, ``update()`` calls load under the store RLock,
    so threads simply serialise.
    """
    orig = store.load

    def slow():
        data = orig()
        time.sleep(delay)
        return data

    store.load = slow


def _run_threads(fn, n):
    """Run *fn* in *n* threads released together; return the list of results."""
    barrier = threading.Barrier(n)
    out: list = [None] * n

    def worker(i):
        barrier.wait(timeout=10)
        out[i] = fn(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return out


def test_f1_file_undo():
    print("F1 file_undo — concurrent record_undo keeps every entry")
    store = file_undo._store
    # Fresh store for this check.
    if store.path().exists():
        store.path().unlink()
    _slow_load(store)
    try:
        n = 8
        _run_threads(lambda i: file_undo.record_undo(f"user{i}", "move", [{"src": f"/a{i}", "dst": f"/b{i}"}]), n)
    finally:
        del store.load  # restore the class method
    data = store.load()
    missing = [f"user{i}" for i in range(n) if not (data.get(f"user{i}") or [])]
    check("F1 concurrent record_undo: no lost entries", not missing, f"missing users: {missing}")

    # Behaviour preserved: newest-first order, cap, pop.
    for i in range(7):  # MAX_ENTRIES_PER_USER == 5
        file_undo.record_undo("capuser", "rename", [{"src": f"/s{i}", "dst": f"/d{i}"}])
    stack = store.load().get("capuser") or []
    check("F1 cap preserved (<=5 entries)", len(stack) <= file_undo.MAX_ENTRIES_PER_USER, f"len={len(stack)}")
    latest = file_undo.latest_undo("capuser")
    check("F1 latest is newest", bool(latest) and latest["items"][0]["src"] == "/s6", str(latest))
    popped = [file_undo.pop_undo("capuser") for _ in range(len(stack))]
    first = popped[0] if popped and popped[0] is not None else None
    check(
        "F1 pop returns entries newest-first",
        all(p is not None for p in popped) and bool(first) and first["items"][0]["src"] == "/s6",
    )
    check("F1 pop on empty returns None", file_undo.pop_undo("capuser") is None)


def test_f2_qb_api_key():
    print("F2 qb_get_api_key — concurrent first use yields one key")
    store = download_config._CONFIG_STORE
    if store.path().exists():
        store.path().unlink()
    _slow_load(store)
    try:
        keys = _run_threads(lambda i: download_config.qb_get_api_key(), 8)
    finally:
        del store.load
    distinct = set(keys)
    check("F2 all callers get the same key", len(distinct) == 1, f"distinct keys: {len(distinct)}")
    stored = json.loads(store.path().read_text()) if store.path().exists() else {}
    check("F2 stored key matches returned key", stored.get("qb_api_key") in distinct)
    # Behaviour preserved: subsequent calls reuse the stored key.
    again = download_config.qb_get_api_key()
    check("F2 later call reuses key", again == (keys[0] if len(distinct) == 1 else again))


def test_f3_terminal_pastes():
    print("F3 terminal pastes — trim cap + TTL sweep preserved, concurrent records safe")
    tmp = Path(tempfile.mkdtemp(prefix="ethos-test-pastes-"))
    keep_backup = terminal._PASTE_REGISTRY_KEEP
    ttl_backup = terminal._PASTE_TTL_S
    try:
        terminal._PASTE_REGISTRY_KEEP = 5
        paths = []
        for i in range(8):
            p = tmp / f"pasted-{i}.txt"
            p.write_text("x")
            paths.append(p)
            terminal.record_paste(str(p))
        entries = terminal._pastes_store().load()
        check("F3 registry trimmed to cap", isinstance(entries, list) and len(entries) <= 5, f"len={len(entries)}")
        kept = {e["path"] for e in entries}
        overflow_gone = all(not paths[i].exists() for i in range(3))
        check("F3 overflow files deleted", overflow_gone)
        check("F3 newest entries kept", all(str(p) in kept for p in paths[3:]))

        # TTL sweep: backdate the oldest kept entry, sweep removes it + its file.
        store = terminal._pastes_store()
        store.update(lambda d: d.__setitem__(0, {**d[0], "created": time.time() - ttl_backup - 10}) if d else None)
        removed = terminal.sweep_pastes()
        check("F3 sweep removes expired entry", removed == 1, f"removed={removed}")
        check("F3 sweep deleted the file", not Path(entries[0]["path"]).exists())
        check("F3 sweep keeps fresh entries", len(store.load()) == 4)

        # Concurrent record_paste: registry stays a valid bounded list.
        terminal._PASTE_REGISTRY_KEEP = 50
        _slow_load(store)
        try:
            _run_threads(lambda i: terminal.record_paste(str(tmp / f"pasted-c{i}.txt")), 6)
        finally:
            del store.load
        final = store.load()
        check("F3 concurrent records: bounded valid list", isinstance(final, list) and len(final) <= 50)
    finally:
        terminal._PASTE_REGISTRY_KEEP = keep_backup
        terminal._PASTE_TTL_S = ttl_backup
        shutil.rmtree(tmp, ignore_errors=True)


def test_f4_photos_ml_cache():
    print("F4 photos ML tag cache — eviction order preserved, concurrent writes safe")
    store = photos_ml_service._tag_store("rmwuser")
    if store.path().exists():
        store.path().unlink()
    max_backup = photos_ml_service.TAG_CACHE_MAX
    try:
        photos_ml_service.TAG_CACHE_MAX = 3
        base = time.time()
        for i in range(4):  # oldest first; the first must be evicted
            photos_ml_service.cache_tags("rmwuser", f"/photo{i}.jpg", ["tagA"], computed_at=base + i)
        cached = photos_ml_service.load_tag_cache("rmwuser")
        check("F4 cache bounded to max", len(cached) == 3, f"len={len(cached)}")
        check("F4 oldest evicted (order preserved)", "/photo0.jpg" not in cached and "/photo3.jpg" in cached)

        photos_ml_service.TAG_CACHE_MAX = 50  # concurrency phase: cap must not evict our writes
        _slow_load(store)
        try:
            _run_threads(
                lambda i: photos_ml_service.cache_tags(
                    "rmwuser", f"/conc{i}.jpg", [f"t{i}"], computed_at=base + 100 + i
                ),
                6,
            )
        finally:
            del store.load
        cached2 = photos_ml_service.load_tag_cache("rmwuser")
        check("F4 concurrent cache writes: bounded", len(cached2) <= photos_ml_service.TAG_CACHE_MAX)
        written = {f"/conc{i}.jpg" for i in range(6)}
        check("F4 concurrent writes keep newest entries", written.issubset(set(cached2)), f"kept={sorted(cached2)}")
    finally:
        photos_ml_service.TAG_CACHE_MAX = max_backup


def main():
    try:
        test_f1_file_undo()
        test_f2_qb_api_key()
        test_f3_terminal_pastes()
        test_f4_photos_ml_cache()
    finally:
        if _OWN_DATA:
            shutil.rmtree(os.environ.get("ETHOS_DATA_DIR", ""), ignore_errors=True)
    print()
    failures = [name for name, ok, _ in results if not ok]
    if failures:
        print(f"FAILED: {len(failures)} check(s) — {', '.join(failures)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
