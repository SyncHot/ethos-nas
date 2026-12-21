#!/usr/bin/env python3
"""Music /stream proxy — resolve retry regression (#268).

YouTube bot-checks and transient engine hiccups fail individual resolve
requests at random; ``music_media_proxy._resolve_with_retry`` must give a
failed resolve exactly one more attempt before the client sees a 502, while
a 503 (engine not installed) must pass through untouched.

Runs entirely in-process (no server, no network): the engine call and the
upstream opener are faked.

    .venv/bin/python tests/test_music_stream_proxy.py
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Importing the routers registers JSON stores — keep them out of backend/data/.
os.environ.setdefault("ETHOS_DATA_DIR", tempfile.mkdtemp(prefix="ethos-music-stream-"))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from backend.services import music_media_proxy as P  # noqa: E402
from backend.services import ytdlp_service  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def make_request(headers: dict[str, str] | None = None) -> Request:
    """Minimal Starlette request — enough for the header reads the proxy does."""
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/api/music/stream",
            "headers": raw,
            "query_string": b"",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


class FakeUpstream:
    def __init__(self, ctype="audio/mp4", chunks=(b"abc", b""), length="3"):
        self.headers = {"Content-Type": ctype, "Content-Length": length}
        self.status = 200
        self._chunks = list(chunks)
        self.closed = False

    def read(self, size=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        self.closed = True


class FakeResolve:
    """Stand-in for ``ytdlp_service.resolve_stream`` with a scripted outcome."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, video_id):
        self.calls += 1
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def run(coro):
    return asyncio.run(coro)


async def drain(response) -> bytes:
    out = b""
    async for chunk in response.body_iterator:
        out += chunk
    return out


def test_retry_recovers_transient_failure() -> None:
    print("\n[retry recovers a transient resolve failure]")
    fake = FakeResolve(
        HTTPException(status_code=502, detail="Silnik muzyczny: bot check"),
        ("https://cdn.example/x.m4a", "audio/mp4"),
    )
    original_resolve = ytdlp_service.resolve_stream
    original_open = P._open_upstream
    original_delay = getattr(P, "RESOLVE_RETRY_DELAY_SEC", 0)
    ytdlp_service.resolve_stream = fake
    P._open_upstream = lambda url, range_spec: FakeUpstream()
    P.RESOLVE_RETRY_DELAY_SEC = 0  # keep the test fast; the delay is not under test
    try:
        response = run(P.stream_response(make_request(), "vid1"))
        body = run(drain(response))
        check("resolve called twice", fake.calls == 2, f"calls={fake.calls}")
        check("stream returns 200 after retry", response.status_code == 200, str(response.status_code))
        check("body relayed", body == b"abc", repr(body[:40]))
    except Exception as exc:  # noqa: BLE001
        check("stream returns 200 after retry", False, f"{type(exc).__name__}: {exc}")
    finally:
        ytdlp_service.resolve_stream = original_resolve
        P._open_upstream = original_open
        P.RESOLVE_RETRY_DELAY_SEC = original_delay


def test_raw_transport_error_is_retried() -> None:
    print("\n[raw transport error is retried]")
    fake = FakeResolve(
        ConnectionResetError("connection reset by peer"),
        ("https://cdn.example/x.m4a", "audio/mp4"),
    )
    original_resolve = ytdlp_service.resolve_stream
    original_open = P._open_upstream
    original_delay = getattr(P, "RESOLVE_RETRY_DELAY_SEC", 0)
    ytdlp_service.resolve_stream = fake
    P._open_upstream = lambda url, range_spec: FakeUpstream()
    P.RESOLVE_RETRY_DELAY_SEC = 0
    try:
        response = run(P.stream_response(make_request(), "vid2"))
        check("resolve called twice", fake.calls == 2, f"calls={fake.calls}")
        check("stream returns 200 after retry", response.status_code == 200, str(response.status_code))
    except Exception as exc:  # noqa: BLE001
        check("stream returns 200 after retry", False, f"{type(exc).__name__}: {exc}")
    finally:
        ytdlp_service.resolve_stream = original_resolve
        P._open_upstream = original_open
        P.RESOLVE_RETRY_DELAY_SEC = original_delay


def test_persistent_failure_returns_502() -> None:
    print("\n[persistent failure still surfaces 502]")
    fake = FakeResolve(HTTPException(status_code=502, detail="Silnik muzyczny: bot check"))
    original_resolve = ytdlp_service.resolve_stream
    original_delay = getattr(P, "RESOLVE_RETRY_DELAY_SEC", 0)
    ytdlp_service.resolve_stream = fake
    P.RESOLVE_RETRY_DELAY_SEC = 0
    try:
        run(P.stream_response(make_request(), "vid3"))
        check("raises HTTPException", False, "no exception")
    except HTTPException as exc:
        check("raises 502 after both attempts", exc.status_code == 502, str(exc.status_code))
        check("resolve called exactly twice", fake.calls == 2, f"calls={fake.calls}")
    except Exception as exc:  # noqa: BLE001
        check("raises HTTPException", False, f"{type(exc).__name__}: {exc}")
    finally:
        ytdlp_service.resolve_stream = original_resolve
        P.RESOLVE_RETRY_DELAY_SEC = original_delay


def test_engine_missing_is_not_retried() -> None:
    print("\n[503 engine-not-installed passes through without retry]")
    fake = FakeResolve(HTTPException(status_code=503, detail="Silnik muzyczny nie jest zainstalowany"))
    original_resolve = ytdlp_service.resolve_stream
    ytdlp_service.resolve_stream = fake
    try:
        run(P.stream_response(make_request(), "vid4"))
        check("raises HTTPException", False, "no exception")
    except HTTPException as exc:
        check("raises 503 unchanged", exc.status_code == 503, str(exc.status_code))
        check("resolve called exactly once", fake.calls == 1, f"calls={fake.calls}")
    except Exception as exc:  # noqa: BLE001
        check("raises HTTPException", False, f"{type(exc).__name__}: {exc}")
    finally:
        ytdlp_service.resolve_stream = original_resolve


def main() -> int:
    test_retry_recovers_transient_failure()
    test_raw_transport_error_is_retried()
    test_persistent_failure_returns_502()
    test_engine_missing_is_not_retried()
    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
