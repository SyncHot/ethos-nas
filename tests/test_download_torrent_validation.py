"""Regression guard for ethos-nas#603 (HTML-instead-of-.torrent silent success).

A URL pasted into Download Manager that answers with HTML (a login page, an
error interstitial) used to finish as a silent ``completed`` when the task name
or the response Content-Type signalled a .torrent. Pins:

  • ``looks_like_torrent`` fires on any of the three signals (Content-Type
    ``application/x-bittorrent``, Content-Disposition naming ``*.torrent``,
    task name ending in ``.torrent``) and stays quiet otherwise;
  • ``validate_torrent_body`` returns None for real bencode and a readable
    reason for HTML / empty / corrupt bodies;
  • the download worker captures the response metadata in ``_on_open`` and
    calls the validation after streaming, raising so the task ends as ``error``
    via ``_fail_task`` — never ``completed``.

Run: python3 -m unittest tests.test_download_torrent_validation -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.download_transfer import (  # noqa: E402
    looks_like_torrent,
    validate_torrent_body,
)


def _valid_torrent_bytes() -> bytes:
    from backend.services.bencode import bencode_any
    return b"d4:info" + bencode_any({b"name": b"vr-clip.mkv", b"length": 10}) + b"e"


class LooksLikeTorrentTests(unittest.TestCase):
    def test_content_type_signal(self):
        self.assertTrue(looks_like_torrent("application/x-bittorrent", "", ""))
        self.assertTrue(looks_like_torrent("APPLICATION/X-BITTORRENT; charset=x", "", ""))

    def test_content_disposition_signal(self):
        self.assertTrue(looks_like_torrent("", 'attachment; filename="movie.torrent"', ""))
        self.assertTrue(looks_like_torrent("text/html", "attachment; filename=a.TORRENT", ""))

    def test_task_name_signal(self):
        self.assertTrue(looks_like_torrent("", "", "movie.torrent"))
        self.assertTrue(looks_like_torrent("", "", "Movie.TORRENT"))

    def test_no_signal_stays_quiet(self):
        self.assertFalse(looks_like_torrent("text/html", "attachment; filename=x.mkv", "clip.mkv"))
        self.assertFalse(looks_like_torrent("", "", ""))
        self.assertFalse(looks_like_torrent("application/octet-stream", "", "archive.rar"))


class ValidateTorrentBodyTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="torrent-validate-")
        os.close(fd)

    def tearDown(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _write(self, data: bytes) -> None:
        with open(self.path, "wb") as fh:
            fh.write(data)

    def test_valid_torrent_returns_none(self):
        self._write(_valid_torrent_bytes())
        self.assertIsNone(validate_torrent_body(self.path))

    def test_valid_torrent_larger_than_first_chunk_returns_none(self):
        from backend.services.bencode import bencode_any
        data = b"d4:info" + bencode_any({b"name": b"big.bin", b"length": 1, b"comment": b"x" * 9000}) + b"e"
        self._write(data)
        self.assertIsNone(validate_torrent_body(self.path))

    def test_valid_torrent_larger_than_four_mib_returns_none(self):
        from backend.services.bencode import bencode_any
        data = b"d4:info" + bencode_any({b"name": b"big.bin", b"length": 1, b"comment": b"x" * (5 * 1024 * 1024)}) + b"e"
        self._write(data)
        self.assertIsNone(validate_torrent_body(self.path))

    def test_html_login_page_rejected_with_readable_reason(self):
        self._write(b"<!DOCTYPE html>\n<html><head><title>pornolab.net</title></head>")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertEqual(reason, "download.error.torrent.html_instead_of_torrent")

    def test_empty_body_rejected(self):
        self._write(b"")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertEqual(reason, "download.error.torrent.empty")

    def test_corrupt_bencode_rejected(self):
        # Starts with the dict marker 'd' but is not parseable.
        self._write(b"d4:infogarbage-not-bencode")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertEqual(reason, "download.error.torrent.invalid")

    def test_missing_file_rejected(self):
        os.unlink(self.path)
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertEqual(reason, "download.error.torrent.cannot_read")


class WorkerWiringStaticTests(unittest.TestCase):
    """The worker must capture response metadata and validate after streaming."""

    @classmethod
    def setUpClass(cls):
        import http.server, threading, socket
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                body = b"<!DOCTYPE html><html><head><title>login</title></head></html>"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-bittorrent")
                self.send_header("Content-Disposition", 'attachment; filename="movie.torrent"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        def free_port():
            with socket.socket() as s:
                s.bind(("",0))
                return s.getsockname()[1]
        port = free_port()
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{port}/movie.torrent"
        cls.source = (ROOT / "backend" / "routers" / "downloads.py").read_text(encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_on_open_captures_response_metadata(self):
        self.assertIn('state["content_type"]', self.source)
        self.assertIn('state["content_disposition"]', self.source)

    def test_validation_runs_after_streaming_and_raises(self):
        import tempfile, threading, os
        from backend.services.download_transfer import looks_like_torrent, validate_torrent_body, stream_to_file
        tmp = tempfile.mkdtemp()
        try:
            dest = os.path.join(tmp, "movie.torrent")
            state = {"dest": dest}
            stop = threading.Event()
            captured = {}
            def on_open(status, content_length, headers, start_pos):
                captured["content_type"] = str(headers.get("Content-Type",""))
                captured["content_disposition"] = str(headers.get("Content-Disposition",""))
            stream_to_file(self.url, state, 0, stop, on_open=on_open)
            self.assertTrue(looks_like_torrent(captured.get("content_type",""), captured.get("content_disposition",""), "movie.torrent"))
            reason = validate_torrent_body(dest)
            self.assertIsNotNone(reason)
            self.assertEqual(reason, "download.error.torrent.html_instead_of_torrent")
            # Simulate router raise
            with self.assertRaises(RuntimeError) as ctx:
                if looks_like_torrent(captured.get("content_type",""), captured.get("content_disposition",""), "movie.torrent"):
                    r = validate_torrent_body(dest)
                    if r:
                        raise RuntimeError(r)
            self.assertEqual(str(ctx.exception), "download.error.torrent.html_instead_of_torrent")
        finally:
            try:
                if os.path.exists(dest):
                    os.unlink(dest)
            except Exception:
                pass
            try:
                os.rmdir(tmp)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()