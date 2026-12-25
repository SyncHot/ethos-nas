#!/usr/bin/env python3
"""In-memory caches must stay bounded (#493, audit #433).

- ``podcast_service._feed_cache`` is keyed by arbitrary user-supplied feed
  URLs: probing many distinct URLs must not grow it past ``FEED_CACHE_MAX``,
  and expired entries are evicted opportunistically on insert.
- ``package_jobs._JOBS`` keeps one entry per package operation: finished-job
  history is capped at ``_MAX_FINISHED_JOBS`` (pruned on insert) and
  queued/running jobs are never dropped.

Runs in-process, no server needed:

    .venv/bin/python tests/test_cache_bounds.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services import package_jobs, podcast_service  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if ok is False and detail else ""))


def test_feed_cache_cap() -> None:
    podcast_service._feed_cache.clear()
    now = 1_000_000.0
    for i in range(podcast_service.FEED_CACHE_MAX + 40):
        podcast_service._cache_put(f"http://feed.example/{i}", now + i, {"title": f"t{i}"})
    check(
        "feed cache capped at FEED_CACHE_MAX",
        len(podcast_service._feed_cache) <= podcast_service.FEED_CACHE_MAX,
        f"size={len(podcast_service._feed_cache)}",
    )
    newest = f"http://feed.example/{podcast_service.FEED_CACHE_MAX + 39}"
    check("newest feed entry survives eviction", newest in podcast_service._feed_cache)
    podcast_service._feed_cache.clear()


def test_feed_cache_expiry() -> None:
    podcast_service._feed_cache.clear()
    now = 2_000_000.0
    podcast_service._feed_cache["http://old.example/a"] = (
        now - podcast_service.FEED_CACHE_TTL - 1,
        {"title": "old"},
    )
    podcast_service._cache_put("http://new.example/b", now, {"title": "new"})
    check(
        "expired feed entry evicted on insert",
        "http://old.example/a" not in podcast_service._feed_cache
        and "http://new.example/b" in podcast_service._feed_cache,
    )
    podcast_service._feed_cache.clear()


def test_feed_response_uses_bounded_cache() -> None:
    # The router path (feed_response) must go through the bounded writer.
    podcast_service._feed_cache.clear()

    def fake_fetch(url: str, limit: int) -> dict:
        return {"title": "t", "description": "", "cover_url": None, "episodes": []}

    async def run() -> None:
        for i in range(podcast_service.FEED_CACHE_MAX + 10):
            await podcast_service.feed_response(f"http://x.example/{i}", 10, fake_fetch)

    asyncio.run(run())
    check(
        "feed_response keeps cache bounded",
        len(podcast_service._feed_cache) <= podcast_service.FEED_CACHE_MAX,
        f"size={len(podcast_service._feed_cache)}",
    )
    podcast_service._feed_cache.clear()


def test_jobs_prune_helper() -> None:
    with package_jobs._LOCK:
        package_jobs._JOBS.clear()
        for i in range(package_jobs._MAX_FINISHED_JOBS + 25):
            package_jobs._JOBS[f"job_done_{i}"] = {
                "id": f"job_done_{i}",
                "status": "success",
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
            }
        for i in range(3):
            package_jobs._JOBS[f"job_run_{i}"] = {
                "id": f"job_run_{i}",
                "status": "running",
                "created_at": "2026-01-01T00:00:59Z",
            }
        package_jobs._prune_finished_locked()
        jobs = dict(package_jobs._JOBS)
    check(
        "finished history capped, running kept",
        len(jobs) == package_jobs._MAX_FINISHED_JOBS + 3 and all(jobs.get(f"job_run_{i}") for i in range(3)),
        f"size={len(jobs)}",
    )
    check(
        "oldest finished evicted first",
        "job_done_0" not in jobs and "job_done_24" not in jobs and "job_done_25" in jobs,
    )
    with package_jobs._LOCK:
        package_jobs._JOBS.clear()


def test_create_prunes_history() -> None:
    # create() must prune finished history on insert (the production path).
    with package_jobs._LOCK:
        package_jobs._JOBS.clear()
        for i in range(package_jobs._MAX_FINISHED_JOBS + 5):
            package_jobs._JOBS[f"old_{i}"] = {
                "id": f"old_{i}",
                "status": "failed",
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
            }
    orig_allowed = package_jobs.pressure_guard.heavy_work_allowed
    package_jobs.pressure_guard.heavy_work_allowed = lambda: True  # deterministic on any box
    try:
        job = package_jobs.create("install", "prune-demo")
    except Exception as exc:
        check("create() prunes finished history", False, f"create raised {exc!r}")
        return
    finally:
        package_jobs.pressure_guard.heavy_work_allowed = orig_allowed
    with package_jobs._LOCK:
        total = len(package_jobs._JOBS)
        has_new = job["id"] in package_jobs._JOBS
        package_jobs._JOBS.pop(job["id"], None)
        package_jobs._ACTIVE_PACKAGES.discard("prune-demo")
    check(
        "create() prunes finished history",
        has_new and total <= package_jobs._MAX_FINISHED_JOBS + 1,
        f"total={total}",
    )


def main() -> int:
    test_feed_cache_cap()
    test_feed_cache_expiry()
    test_feed_response_uses_bounded_cache()
    test_jobs_prune_helper()
    test_create_prunes_history()
    failed = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
