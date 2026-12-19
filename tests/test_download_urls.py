#!/usr/bin/env python3
"""Download URL/path helpers — hoster detection, validation and escapes (no server).

Extracted from `routers/downloads.py` in P2-01.

Run:  .venv/bin/python tests/test_download_urls.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services import download_urls as du  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    print("premium hosters")
    check("exact host", du.is_file_host("https://rapidgator.net/file/x"))
    check("subdomain", du.is_file_host("https://cdn.rapidgator.net/x"))
    check("port and case", du.is_file_host("HTTPS://MEGA.NZ:8080/file"))
    check("unknown host", not du.is_file_host("https://example.com/file"))
    check("malformed url", not du.is_file_host("not a url ::"))

    print("name from url")
    check("path basename", du.name_from_url("https://x.test/a/b/file.mkv?x=1#y") == "file.mkv")
    check("trailing slash fallback", du.name_from_url("https://x.test/dir/") == "download.bin")
    check("empty url fallback", du.name_from_url("") == "download.bin")

    print("url validation")
    for bad in (
        "",
        "   ",
        "file:///etc/passwd",
        "https://",
        "magnet:?xt=urn:btih:x",
        "ftp://user:secret@x.test/file",
        "ftps://user@x.test/file",
    ):
        try:
            du.validate_url(bad)
            check(f"rejects {bad!r}", False, "accepted")
        except ValueError:
            check(f"rejects {bad!r}", True)
    check("trims a valid url", du.validate_url("  https://x.test/a  ") == "https://x.test/a")
    # ftp/ftps run the built-in engine (ethos-nas#168); embedded credentials
    # are refused so no secret reaches the task store.
    check("accepts ftp url", du.validate_url("ftp://x.test/pub/file.bin") == "ftp://x.test/pub/file.bin")
    check("accepts ftps url", du.validate_url("ftps://x.test:990/f") == "ftps://x.test:990/f")
    try:
        du.validate_url("ftp:///file")
        check("ftp host required", False, "accepted")
    except ValueError:
        check("ftp host required", True)

    print("private targets")
    for blocked in ("127.0.0.1", "10.1.2.3", "192.168.1.10", "169.254.1.1", "::1", "fd00::1", "0.0.0.0"):
        check(f"blocks {blocked}", du.is_blocked_ip(blocked))
    check("allows public v4", not du.is_blocked_ip("8.8.8.8"))
    check("allows public v6", not du.is_blocked_ip("2001:4860:4860::8888"))
    check("ignores non-IP text", not du.is_blocked_ip("example.com"))

    print("safe join")
    tmp = Path(tempfile.mkdtemp(prefix="ethos-urls-test-"))
    try:
        base = tmp / "task"
        base.mkdir()
        check("normal child", du.safe_join(str(base), "sub", "f.bin") == str(base / "sub" / "f.bin"))
        try:
            # No parts means "the base itself" — the symlink guard refuses it.
            du.safe_join(str(base))
            check("no parts is rejected like before", False, "accepted")
        except ValueError:
            check("no parts is rejected like before", True)
        for escape in (("..", "etc", "passwd"), ("/etc/passwd",)):
            try:
                du.safe_join(str(base), *escape)
                check(f"rejects {escape}", False, "accepted")
            except ValueError:
                check(f"rejects {escape}", True)
        (tmp / "outside").mkdir()
        os.symlink(tmp / "outside", base / "link")
        try:
            du.safe_join(str(base), "link", "x.bin")
            check("rejects symlink escape", False, "accepted")
        except ValueError:
            check("rejects symlink escape", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("unique destination")
    tmp2 = Path(tempfile.mkdtemp(prefix="ethos-urls-dest-"))
    try:
        first = du.unique_dest(str(tmp2), "file.bin")
        check("free name unchanged", first.endswith("file.bin"))
        Path(first).write_text("x")
        second = du.unique_dest(str(tmp2), "file.bin")
        check("collision gets a suffix", second.endswith("file (1).bin"), second)
        Path(second).write_text("x")
        third = du.unique_dest(str(tmp2), "file.bin")
        check("second collision increments", third.endswith("file (2).bin"), third)
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)

    print("content-disposition parsing (#167)")
    check("plain quoted filename", du.parse_content_disposition('attachment; filename="file.mkv"') == "file.mkv")
    check("plain unquoted filename", du.parse_content_disposition("attachment; filename=file.mkv") == "file.mkv")
    check(
        "RFC 5987 filename* decoded",
        du.parse_content_disposition("attachment; filename*=UTF-8''czyste%20nazwa.mkv") == "czyste nazwa.mkv",
    )
    check(
        "filename* with language tag",
        du.parse_content_disposition("attachment; filename*=UTF-8'en'caf%C3%A9.mkv") == "café.mkv",
    )
    check(
        "filename* wins over filename",
        du.parse_content_disposition("attachment; filename=plain.bin; filename*=UTF-8''x%C3%B3w.mkv") == "xów.mkv",
    )
    check(
        "filename* percent-encoded semicolon stays in the name",
        du.parse_content_disposition("attachment; filename*=UTF-8''a%3Bb.mkv") == "a;b.mkv",
    )
    check(
        "non-UTF-8 charset decoded through its own charset",
        du.parse_content_disposition("attachment; filename*=iso-8859-1''caf%E9.mkv") == "café.mkv",
    )
    check(
        "unknown charset falls back to the plain filename",
        du.parse_content_disposition("attachment; filename*=x-y''abc; filename=plain.bin") == "plain.bin",
    )
    check(
        "path traversal in filename* is basenamed",
        du.parse_content_disposition("attachment; filename*=UTF-8''..%2F..%2Fetc%2Fpasswd") == "passwd",
    )
    check("empty header → ''", du.parse_content_disposition("") == "")
    check("no filename params → ''", du.parse_content_disposition("attachment") == "")

    print("task header allowlist (#167)")
    check("None → {}", du.sanitize_task_headers(None) == {})
    check("empty dict → {}", du.sanitize_task_headers({}) == {})
    check(
        "allowlist canonical casing",
        du.sanitize_task_headers(
            {"referer": "https://x.test/", "COOKIE": "a=b", "authorization": "Bearer t", "user-agent": "UA"}
        )
        == {"Referer": "https://x.test/", "Cookie": "a=b", "Authorization": "Bearer t", "User-Agent": "UA"},
    )
    for bad, label in (
        ({"Host": "evil"}, "unknown key"),
        ({"X-Forwarded-For": "1.2.3.4"}, "custom key"),
        ({"Referer": 42}, "non-string value"),
        ({"Cookie": "a\r\nX-Injected: 1"}, "CRLF injection"),
        ({"Referer": "x" * 5000}, "oversized value"),
    ):
        try:
            du.sanitize_task_headers(bad)
            check(f"rejects {label}", False, "accepted")
        except ValueError:
            check(f"rejects {label}", True)
    try:
        du.sanitize_task_headers({f"Referer{i}": "x" for i in range(9)})
        check("rejects more than 8 entries", False, "accepted")
    except ValueError:
        check("rejects more than 8 entries", True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        return 1
    print("All download URL checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
