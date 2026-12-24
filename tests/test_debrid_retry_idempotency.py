#!/usr/bin/env python3
"""Unit tests for debrid retry idempotency (#420, offline — fake transport).

`_http_json` must retry 429/5xx/network errors ONLY for idempotent methods
(GET/HEAD/OPTIONS/DELETE). Mutating POSTs (addMagnet / magnet-upload /
createtorrent / selectFiles) are never replayed: a lost response after the
provider accepted the request would otherwise create a duplicate torrent.

Run:  .venv/bin/python tests/test_debrid_retry_idempotency.py
"""

import io
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.services.debrid as debrid  # noqa: E402

_failures = 0


def check(name, ok, detail=""):
    global _failures
    if not ok:
        _failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" + "" if not ok else ""))


def http_error(code: int, body: bytes = b'{"error": "boom"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.example/x", code, "err", Message(), io.BytesIO(body))


class FakeTransport:
    """Counts urlopen calls and replays a scripted list of outcomes.

    Each outcome is either an Exception instance (raised) or bytes (200 body).
    """

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        body = outcome

        class _Resp:
            def read(self_inner):
                return body

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

        return _Resp()


def run(outcomes, **kwargs):
    """Run _http_json against the fake transport; returns (result_or_exc, calls).

    The transport is captured even when the call raises, so tests can assert
    how many requests were actually sent.
    """
    transport = FakeTransport(outcomes)
    try:
        with mock.patch.object(urllib.request, "urlopen", transport), mock.patch("time.sleep"):
            result = debrid._http_json("https://api.example/x", **kwargs)
    except Exception as exc:  # noqa: BLE001 — tests inspect the error themselves
        return exc, transport.calls
    return result, transport.calls


def main() -> int:
    print("debrid retry idempotency (#420)")

    # ── Idempotent methods still retry transient failures ────────────────────
    res, calls = run([http_error(502), http_error(503), b'{"ok": 1}'], method="GET")
    check("GET retries 502/503 and succeeds", res == {"ok": 1} and calls == 3, f"calls={calls}")

    res, calls = run([http_error(429), b'{"ok": 1}'], method="DELETE")
    check("DELETE retries 429 and succeeds", res == {"ok": 1} and calls == 2, f"calls={calls}")

    # ── Mutating POSTs are NEVER replayed (no duplicate torrents) ────────────
    exc, calls = run([http_error(502), b'{"id": 1}'], method="POST", data=b"magnet=x")
    check(
        "POST 502 raises ProviderHTTPError without retry",
        isinstance(exc, debrid.ProviderHTTPError) and exc.status == 502 and calls == 1,
        f"calls={calls}",
    )

    exc, calls = run([TimeoutError("read timeout"), b'{"id": 1}'], method="POST", data=b"magnet=x")
    check(
        "POST network error is not retried",
        isinstance(exc, RuntimeError) and "unreachable" in str(exc) and calls == 1,
        f"calls={calls}",
    )

    # GET network errors still retry (regression guard for the old behaviour).
    res, calls = run([TimeoutError("timeout"), b'{"ok": 1}'], method="GET")
    check("GET network error retries and succeeds", res == {"ok": 1} and calls == 2, f"calls={calls}")

    # ── End-to-end through the public dispatcher: addMagnet 502 → one call ───
    transport = FakeTransport([http_error(502), b'{"id": 99}'])
    with mock.patch.object(urllib.request, "urlopen", transport), mock.patch("time.sleep"):
        try:
            debrid.add_magnet("realdebrid", "token", "magnet:?xt=urn:btih:" + "a" * 40)
        except debrid.ProviderHTTPError:
            check(
                "add_magnet does not replay after a lost 502 response", transport.calls == 1, f"calls={transport.calls}"
            )
        else:
            check("add_magnet does not replay after a lost 502 response", False)

    # TorBox createtorrent — same guarantee.
    transport = FakeTransport([http_error(504), b'{"success": true, "data": {"id": 5}}'])
    with mock.patch.object(urllib.request, "urlopen", transport), mock.patch("time.sleep"):
        try:
            debrid.add_magnet("torbox", "token", "magnet:?xt=urn:btih:" + "b" * 40)
        except debrid.ProviderHTTPError:
            check(
                "createtorrent is not replayed after a lost 504 response",
                transport.calls == 1,
                f"calls={transport.calls}",
            )
        else:
            check("createtorrent is not replayed after a lost 504 response", False)

    print(f"\n{'FAIL' if _failures else 'OK'} — {_failures} failure(s)")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
