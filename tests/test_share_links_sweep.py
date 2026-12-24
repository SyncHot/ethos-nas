"""Unit test — share_links_service expired-link sweep (#424).

Expired links (past `expires_at`) must be purged from the store so it never
grows without bound and the management panel stays clean. Active and
limit-reached links must survive; `record_download` counters are untouched.

Run:  .venv/bin/python tests/test_share_links_sweep.py   (no server needed)
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["ETHOS_DATA_DIR"] = tempfile.mkdtemp(prefix="ethos-share-links-sweep-")
os.environ["ETHOS_JWT_SECRET"] = "share-links-sweep-test-secret"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _past_iso() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds").replace("+00:00", "Z")


def main():
    from backend.services import share_links_service as svc

    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "shared.txt"
        target.write_text("hello")

        # Seed three links: active, expiring-soon (will be aged below), limit-capped.
        active = svc.create_link(str(target), name="active", expires_in_days=7, owner="alice")
        doomed = svc.create_link(str(target), name="doomed", expires_in_days=1, owner="bob")
        capped = svc.create_link(str(target), name="capped", max_downloads=2, owner="carol")

        # Age the "doomed" link into the past by rewriting the store directly
        # (expires_in_days must be > 0 at creation time).
        raw = json.loads(Path(svc.DATA_FILE).read_text())
        for link in raw["links"]:
            if link["id"] == doomed["id"]:
                link["expires_at"] = _past_iso()
        Path(svc.DATA_FILE).write_text(json.dumps(raw))

        # Precondition: all three stored before the sweep (list_links sweeps, so
        # read the raw store here).
        raw = json.loads(Path(svc.DATA_FILE).read_text())
        assert {l["name"] for l in raw["links"]} == {"active", "doomed", "capped"}

        # Sweep via list_links() (management read) removes only the expired one.
        links = svc.list_links()
        assert {l["name"] for l in links} == {"active", "capped"}, [l["name"] for l in links]

        # The expired record is gone from the store file itself, not just the list.
        raw = json.loads(Path(svc.DATA_FILE).read_text())
        stored_ids = {l["id"] for l in raw["links"]}
        assert doomed["id"] not in stored_ids
        assert active["id"] in stored_ids and capped["id"] in stored_ids

        # Public token of the purged link is gone (404 path), others still resolve.
        assert svc.get_by_token(doomed["token"]) is None
        assert svc.get_by_token(active["token"]) is not None

        # purge_expired() is idempotent and reports counts.
        assert svc.purge_expired() == 0

        # record_download / limits unaffected for surviving links (#424 AC3).
        svc.record_download(capped["id"])
        svc.record_download(capped["id"])
        link = svc.get_link(capped["id"])
        assert link is not None
        assert link["downloads"] == 2
        assert svc.link_status(link) == "limit_reached"
        # limit_reached links survive the sweep.
        assert {l["name"] for l in svc.list_links()} == {"active", "capped"}

    print("PASS: share_links expired sweep (#424)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
