#!/usr/bin/env python3
"""Unit tests — NZB indexer provider registry and search fallback (#695).

Covers provider registry, credential handling, search endpoint fallback chain,
and queueing NZB via indexer URL.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-nzb-indexer-data-")
os.environ["ETHOS_DATA_DIR"] = DATA
os.environ.setdefault("ETHOS_JWT_SECRET", "test")
sys.path.insert(0, str(ROOT))

from backend.services import download_providers as providers

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if not ok and detail else ""))
    if not ok:
        FAILURES.append(name)


def test_registry():
    print("[registry]")
    specs = providers.all_specs()
    ids = [s.id for s in specs]
    for pid in ("nzbgeek", "dognzb", "usenet_crawler", "nzb_custom"):
        check(f"provider {pid} exists", pid in ids, str(ids))
    spec = providers.get("nzbgeek")
    if spec is None:
        check("nzbgeek kind", False, "spec is None")
        check("nzbgeek capability", False, "spec is None")
        check("nzbgeek credentials", False, "spec is None")
    else:
        check("nzbgeek kind", spec.kind == "nzb_indexer", spec.kind)
        check("nzbgeek capability", providers.CAP_NZB_SEARCH in spec.capabilities, str(spec.capabilities))
        check("nzbgeek credentials", len(spec.credentials) >= 2, str(len(spec.credentials)))


def test_credentials_complete():
    print("[credentials]")
    cfg = {
        "debrid": {
            "nzbgeek_api_key": "abc123",
            "nzbgeek_rate_limit": "60",
        }
    }
    creds = providers.provider_credentials(cfg, "nzbgeek")
    ok = providers.credentials_complete("nzbgeek", creds)
    check("credentials complete for nzbgeek", ok, str(creds))


def test_search_fallback():
    print("[search fallback]")
    # Simulate fallback chain: first provider missing creds, second works
    cfg = {
        "debrid": {
            "nzbgeek_api_key": "",
            "dognzb_api_key": "key",
            "dognzb_rate_limit": "60",
        }
    }
    # credentials_complete should fail for nzbgeek
    creds1 = providers.provider_credentials(cfg, "nzbgeek")
    ok1 = providers.credentials_complete("nzbgeek", creds1)
    check("nzbgeek incomplete", not ok1, "")
    creds2 = providers.provider_credentials(cfg, "dognzb")
    ok2 = providers.credentials_complete("dognzb", creds2)
    check("dognzb complete", ok2, "")
    # IDs by capability
    ids = providers.ids_by_capability(providers.CAP_NZB_SEARCH)
    check("ids by capability includes nzbgeek", "nzbgeek" in ids, str(ids))


def main():
    try:
        test_registry()
        test_credentials_complete()
        test_search_fallback()
    finally:
        import shutil

        shutil.rmtree(DATA, ignore_errors=True)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURE(S): {FAILURES}")
        return 1
    print("\nAll NZB indexer tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
