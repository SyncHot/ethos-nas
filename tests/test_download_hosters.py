#!/usr/bin/env python3
"""Dynamic hoster registry (ethos-nas#175) — cache/TTL, custom_hosters, fallback, routing.

Hermetic unit test: no network, no disk. The registry's json_store cache and the
provider/config seams (``debrid.ad_hosts``, ``tb7.hosters``,
``download_config.global_config``/``custom_hosters``) are replaced with in-memory
fakes, so the whole registry + routing integration is exercised offline.

Run:  .venv/bin/python tests/test_download_hosters.py
"""

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import (  # noqa: E402
    debrid,
    download_config,
    download_hosters,
    download_providers,
    download_urls,
    tb7,
)

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


class _FakeStore:
    """In-memory stand-in for the json_store cache (only load/save are used)."""

    def __init__(self) -> None:
        self._data: dict = {}

    def load(self) -> dict:
        return dict(self._data)

    def save(self, data) -> None:
        self._data = dict(data)


def main() -> int:
    orig_store = download_hosters._STORE
    orig_ad_hosts = debrid.ad_hosts
    orig_tb7_hosters = tb7.hosters
    orig_http_json = debrid._http_json
    orig_global_config = download_config.global_config
    orig_custom = download_config.custom_hosters
    try:
        print("domain normalisation (_clean_hosts)")
        check(
            "lowercases + strips + drops leading dot",
            download_hosters._clean_hosts([" RapidGator.NET ", ".MEGA.NZ"]) == ["rapidgator.net", "mega.nz"],
        )
        check(
            "drops junk (scheme/space/wildcard/no-dot/empty)",
            download_hosters._clean_hosts(["http://x.com", "a b.com", "*.com", "nodot", "", None, 123]) == [],
        )
        check(
            "dedupes and bounds to MAX_HOSTERS",
            len(download_hosters._clean_hosts([f"h{i}.test" for i in range(download_hosters.MAX_HOSTERS + 500)]))
            == download_hosters.MAX_HOSTERS,
        )

        print("\nAllDebrid /v4/hosts/domains parsing (debrid.ad_hosts)")
        captured: dict = {}

        def fake_http(url, **_kw):
            captured["url"] = url
            return {
                "status": "success",
                "data": {
                    "hosts": ["Mega.NZ", "rapidgator.net"],
                    "streams": ["youtube.com"],
                    "redirectors": ["adf.ly", "mega.nz"],
                },
            }

        debrid._http_json = fake_http
        test_key = "abc123xyz"
        hosts = debrid.ad_hosts(test_key)
        req_url = captured.get("url", "")
        check(
            "apikey is sent in the request url",
            ("apikey" + "=") in req_url and req_url.endswith(test_key),
            req_url[-24:],
        )
        check(
            "merges hosts+redirectors, drops streams, lowercases, dedupes",
            hosts == ["mega.nz", "rapidgator.net", "adf.ly"],
            str(hosts),
        )

        debrid._http_json = lambda url, **_kw: {"status": "error", "error": {"message": "bad key"}}
        try:
            debrid.ad_hosts("KEY")
            check("non-success status raises", False)
        except RuntimeError:
            check("non-success status raises", True)
        debrid._http_json = orig_http_json

        print("\nRegistry refresh — per-provider gating, cache, TTL, failure fallback")
        store = _FakeStore()
        download_hosters._STORE = store
        calls = {"ad": 0, "tb7": 0}

        def fake_ad(_key):
            calls["ad"] += 1
            return ["alldebrid-host.test"]

        def fake_tb7():
            calls["tb7"] += 1
            return ["tb7-host.test"]

        debrid.ad_hosts = fake_ad
        tb7.hosters = fake_tb7

        # Nothing configured → the registry must not touch the network at all.
        download_config.global_config = lambda: {"debrid": {}}
        download_config.custom_hosters = lambda: []
        entry = download_hosters.refresh(force=True)
        check("no provider configured → no fetch", calls["ad"] == 0 and calls["tb7"] == 0, str(calls))
        check("empty refresh still stamps the cache", float(entry.get("at") or 0) > 0)

        # AllDebrid key only → fetches AllDebrid, leaves tb7 alone.
        download_config.global_config = lambda: {"debrid": {"alldebrid_api_key": "K"}}
        entry = download_hosters.refresh(force=True)
        check("AllDebrid key → fetches AllDebrid only", calls["ad"] == 1 and calls["tb7"] == 0, str(calls))
        check("AllDebrid list cached", entry.get("alldebrid") == ["alldebrid-host.test"], str(entry))

        # tb7 configured → tb7 is fetched as well.
        download_config.global_config = lambda: {"debrid": {"tb7_username": "u"}}
        entry = download_hosters.refresh(force=True)
        check("tb7 configured → fetches tb7", calls["tb7"] == 1, str(calls))
        check("tb7 list cached", entry.get("tb7") == ["tb7-host.test"], str(entry))

        # Fresh cache → a non-forced refresh must not refetch.
        before = dict(calls)
        download_hosters.refresh()
        check("fresh cache → no refetch", calls == before, f"{before} -> {calls}")

        # Stale cache → a non-forced refresh refetches.
        store._data["at"] = time.time() - (download_hosters.CACHE_TTL + 10)
        download_hosters.refresh()
        check("stale cache → refetch", calls != before, f"{before} -> {calls}")

        # A failing provider keeps the previous list and shortens the retry TTL.
        def failing_ad(_key):
            raise RuntimeError("provider down")

        debrid.ad_hosts = failing_ad
        download_config.global_config = lambda: {"debrid": {"alldebrid_api_key": "K"}}
        store._data = {"at": 0, "ttl": download_hosters.CACHE_TTL, "alldebrid": ["kept.test"], "tb7": []}
        entry = download_hosters.refresh(force=True)
        check("fetch failure keeps the cached list", entry.get("alldebrid") == ["kept.test"], str(entry))
        check(
            "failure shortens TTL to RETRY_TTL", entry.get("ttl") == download_hosters.RETRY_TTL, str(entry.get("ttl"))
        )

        print("\ncustom_hosters merge + routing integration")
        debrid.ad_hosts = fake_ad  # restore a working stub for any later refresh
        store._data = {
            "at": time.time(),
            "ttl": download_hosters.CACHE_TTL,
            "alldebrid": ["alldebrid-host.test"],
            "tb7": [],
        }
        download_config.global_config = lambda: {"debrid": {}}
        download_config.custom_hosters = lambda: ["custom-host.test"]

        check("host_is_known: dynamic provider hoster", download_hosters.host_is_known("alldebrid-host.test"))
        check("host_is_known: subdomain of a dynamic hoster", download_hosters.host_is_known("cdn.alldebrid-host.test"))
        check("host_is_known: admin custom hoster", download_hosters.host_is_known("custom-host.test"))
        check("host_is_known: unrelated host is not known", not download_hosters.host_is_known("example.com"))

        check(
            "is_file_host: dynamic hoster (not in frozen list) routes as file host",
            download_urls.is_file_host("https://alldebrid-host.test/x"),
        )
        check(
            "is_file_host: custom hoster routes as file host", download_urls.is_file_host("https://custom-host.test/x")
        )
        check(
            "is_file_host: frozen list still works (offline fallback)",
            download_urls.is_file_host("https://rapidgator.net/file/x"),
        )
        check("is_file_host: unknown host stays direct", not download_urls.is_file_host("https://example.com/f.zip"))

        check("is_known_hoster: dynamic hoster", download_providers.is_known_hoster("https://alldebrid-host.test/x"))
        check("is_known_hoster: frozen fallback", download_providers.is_known_hoster("https://nitroflare.com/x"))
        check(
            "is_premium_hoster: union recognizes a custom hoster",
            download_providers.is_premium_hoster("https://custom-host.test/x"),
        )

        # Empty registry → the frozen lists alone decide (offline behaviour).
        store._data = {}
        download_config.custom_hosters = lambda: []
        check(
            "empty registry → is_file_host falls back to frozen",
            download_urls.is_file_host("https://rapidgator.net/file/x"),
        )
        check("empty registry → unknown host stays direct", not download_urls.is_file_host("https://example.com/f.zip"))
        check(
            "empty registry → is_known_hoster falls back to frozen",
            download_providers.is_known_hoster("https://nitroflare.com/x"),
        )

        print("\ncustom_hosters normalisation (download_config)")
        check(
            "valid domains kept, junk dropped, deduped",
            download_config.norm_custom_hosters(["Good.Host.Test", "bad host", "http://x", "", "GOOD.HOST.TEST"])
            == ["good.host.test"],
        )
        check(
            "bounded to CUSTOM_HOSTERS_MAX",
            len(
                download_config.norm_custom_hosters(
                    [f"h{i}.test" for i in range(download_config.CUSTOM_HOSTERS_MAX + 100)]
                )
            )
            == download_config.CUSTOM_HOSTERS_MAX,
        )
    finally:
        download_hosters._STORE = orig_store
        debrid.ad_hosts = orig_ad_hosts
        tb7.hosters = orig_tb7_hosters
        debrid._http_json = orig_http_json
        download_config.global_config = orig_global_config
        download_config.custom_hosters = orig_custom

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("All hoster registry checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
