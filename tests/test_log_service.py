#!/usr/bin/env python3
"""Unified log store — unit contract (no server, no shared data).

Covers docs/logs.md invariants:
  • envelope shape + app/source attribution
  • ring cap, INFO+ persistence, DEBUG memory-only
  • rotation (1 MiB × N in production, tiny override here)
  • restart reload, dedupe `count`, credential redaction, clear
  • legacy `app_events.jsonl` import + archive

    .venv/bin/python tests/test_log_service.py
"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.log_service import LogService  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ethos-log-store-"))
    store_dir = tmp / "logs"
    service = LogService(store_dir, ring_size=100, max_bytes=4096, file_count=3, dedupe_window=60)

    print("\n[envelope]")
    service.record("info", "ethos-nas.routers.files", "copied 3 files")
    service.record("warning", "browser:logs", "filter failed", "stack", app="browser")
    service.record("error", "pkg-ui", "scan crashed", "traceback", app="pkg:antivirus")
    items = service.get(10)
    check("newest first", items[0]["message"] == "scan crashed", str(items[0])[:120])
    check("app is stored verbatim", {item["app"] for item in items} == {"core", "browser", "pkg:antivirus"})
    check("envelope keys", {"id", "ts", "level", "app", "source", "message", "detail", "count"} <= set(items[0]))
    check(
        "level filter is hierarchical",
        all(item["level"] in ("warning", "error") for item in service.get(10, level="warning")),
    )
    check("app filter matches package prefix", len(service.get(10, app="pkg")) == 1)

    print("\n[ring + persistence]")
    for index in range(150):
        service.record("info", "ring-probe", f"line {index}")
    check("ring is capped", service.stats()["ring"] == 100, str(service.stats()))
    service.record("debug", "ring-probe", "debug-only-marker")
    reloaded = LogService(store_dir, ring_size=100, max_bytes=4096, file_count=3)
    messages = [item["message"] for item in reloaded.get(500)]
    check("INFO survives a restart", any("line 149" == msg for msg in messages))
    check("DEBUG stays in memory", "debug-only-marker" not in messages)

    print("\n[rotation]")
    for index in range(40):
        service.record("info", "rotate-probe", f"rotation {index} " + "x" * 300)
    rotated = sorted(path.name for path in store_dir.glob("events.*.jsonl"))
    check("rotated generations exist", bool(rotated), str(rotated))
    check("generation count respects ETHOS_LOG_FILES", len(rotated) <= 3, str(rotated))
    check(
        "active file stays under the cap",
        (store_dir / "events.jsonl").stat().st_size <= 4096,
        str((store_dir / "events.jsonl").stat().st_size),
    )

    print("\n[dedupe]")
    before = service.stats()["ring"]
    service.record("error", "dedupe-probe", "same failure")
    service.record("error", "dedupe-probe", "same failure")
    after = service.get(500)
    deduped = [item for item in after if item["message"] == "same failure"]
    check("identical events collapse to one row", len(deduped) == 1, str(deduped))
    check("the row carries a repeat count", deduped[0]["count"] == 2, str(deduped[0]))
    check(
        "the duplicate did not add a ring row",
        service.stats()["ring"] == before,
        f"{before} -> {service.stats()['ring']}",
    )

    print("\n[dedupe persistence across restart]")
    dedupe_dir = Path(tempfile.mkdtemp(prefix="ethos-log-dedupe-")) / "logs"
    svc = LogService(dedupe_dir, ring_size=100, max_bytes=4096, file_count=3, dedupe_window=60)
    for _ in range(25):
        svc.record("error", "restart-probe", "disk write failed")
    reloaded_dedupe = LogService(dedupe_dir, ring_size=100, max_bytes=4096, file_count=3)
    rows = [item for item in reloaded_dedupe.get(500) if item["message"] == "disk write failed"]
    # The repeated message is persisted as snapshot rows (count 1, then a
    # refresh at every 10th duplicate); the reload must collapse them into a
    # single entry carrying the newest persisted count.
    check("restart keeps one row per repeated message", len(rows) == 1, str([item["count"] for item in rows]))
    check("the reloaded row carries the summed count", bool(rows) and rows[0]["count"] == 20, str(rows[:1]))

    print("\n[redaction]")
    service.record(
        "error",
        "secret-probe",
        "GET /x?token=abcdef123456 password=hunter2 api_key=deadbeef",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig ethics ethos_0123456789abcdef0123456789abcdef0123456789abcdef",
    )
    secret = next(item for item in service.get(5) if item["source"] == "secret-probe")
    blob = secret["message"] + " " + secret["detail"]
    check("token values are redacted", "abcdef123456" not in blob, blob[:160])
    check("passwords are redacted", "hunter2" not in blob, blob[:160])
    check("API keys are redacted", "ethos_0123456789" not in blob, blob[:160])
    check("bearer values are redacted", "eyJhbGciOiJIUzI1NiJ9" not in blob, blob[:160])

    # Audit #434 F1 regressions: credential-bearing URLs, Basic auth, PEM
    # blocks and provider key shapes must never reach the ring/file.
    from backend.services.log_service import redact  # noqa: E402

    url_case = redact("connect https://alice:***@192.168.1.5:8096/api failed")
    check("URL userinfo is masked", "alice" not in url_case and "***:***@" in url_case, url_case)
    basic_case = redact("Authorization: Basic YWxpY2U6c3VwZXJzZWNyZXQ=")
    check("Basic auth values are redacted", "YWxpY2U6c3VwZXJzZWNyZXQ" not in basic_case, basic_case)
    pem_case = redact("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\ndef\n-----END OPENSSH PRIVATE KEY-----")
    check("PEM private-key blocks are redacted", "abc" not in pem_case, pem_case[:80])
    open_pem = redact("truncated -----BEGIN RSA PRIVATE KEY----- MIIEvQ")
    check("lone PEM opener is redacted", "MIIEvQ" not in open_pem, open_pem)
    sk_case = redact("key sk-proj-abc123def456ghi789jkl012mno345 used")
    check("sk- shaped keys are redacted", "sk-proj" not in sk_case, sk_case)
    ghp_case = redact("token ghp_abc123XYZsecret9876543210secret leaked")
    check("ghp_ shaped keys are redacted", "ghp_" not in ghp_case, ghp_case)
    xkey_case = redact("X-API-Key: ***")
    check("X-API-Key headers are redacted", "***" not in xkey_case, xkey_case)
    prose = redact("copied 3 files to /mnt/data and restarted the service; task-12 finished ok")
    check(
        "no false positives on normal prose",
        prose == "copied 3 files to /mnt/data and restarted the service; task-12 finished ok",
        prose,
    )

    print("\n[legacy import]")
    legacy_tmp = Path(tempfile.mkdtemp(prefix="ethos-log-legacy-"))
    legacy_file = legacy_tmp / "app_events.jsonl"
    legacy_file.write_text(
        json.dumps(
            {
                "ts": 1763000000.0,
                "level": "error",
                "source": "ethos-nas.routers.files",
                "message": "legacy row",
                "detail": "old",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    imported = LogService(legacy_tmp / "logs", ring_size=100, max_bytes=4096, file_count=3)
    imported.import_legacy(legacy_file)
    check("legacy rows are imported", any(item["message"] == "legacy row" for item in imported.get(10)))
    check(
        "legacy file is archived, not deleted",
        (legacy_tmp / "logs" / "legacy-app-events.jsonl").exists() and not legacy_file.exists(),
    )

    print("\n[rotation failure (#491)]")
    fail_dir = Path(tempfile.mkdtemp(prefix="ethos-log-rotfail-")) / "logs"
    svc = LogService(fail_dir, ring_size=100, max_bytes=4096, file_count=3, dedupe_window=60)
    original_replace = Path.replace

    def exploding_replace(self, target, *args, **kwargs):
        raise OSError(30, "Read-only file system", str(self))

    Path.replace = exploding_replace
    try:
        for index in range(200):
            svc.record("info", "rotfail-probe", f"line {index} " + "x" * 200)
    finally:
        Path.replace = original_replace

    active = fail_dir / "events.jsonl"
    size = active.stat().st_size if active.exists() else -1
    last_line = active.read_bytes().rsplit(b"\n", 2)[-2] if active.exists() else b""
    check(
        "failed rotation never lets the active file grow past cap + one line",
        0 <= size <= 4096 + len(last_line),
        f"size={size} last_line={len(last_line)}",
    )
    check("_bytes stays consistent with the real file size", svc._bytes == size, f"{svc._bytes} != {size}")
    check("records still land in the ring during failed rotations", svc.stats()["ring"] == 100)
    # Once rotation works again, the backlog must rotate normally.
    svc.record("info", "rotfail-probe", "after recovery")
    check(
        "rotation recovers once failures stop",
        (fail_dir / "events.1.jsonl").exists() and active.stat().st_size < 4096,
        f"events.1={(fail_dir / 'events.1.jsonl').exists()} size={active.stat().st_size}",
    )

    print("\n[clear]")
    cleared = service.clear()
    check("clear reports the removed count", cleared > 0, str(cleared))
    check("ring is empty", service.get(10) == [])
    check("active file is truncated", (store_dir / "events.jsonl").stat().st_size == 0)

    failed = [item for item in _results if not item[1]]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAILED: {name} — {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
