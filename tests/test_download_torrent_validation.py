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

    def test_html_login_page_rejected_with_readable_reason(self):
        self._write(b"<!DOCTYPE html>\n<html><head><title>pornolab.net</title></head>")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertIn("HTML", reason)
        self.assertIn("login", reason)

    def test_empty_body_rejected(self):
        self._write(b"")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertIn("empty", reason)

    def test_corrupt_bencode_rejected(self):
        # Starts with the dict marker 'd' but is not parseable.
        self._write(b"d4:infogarbage-not-bencode")
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertIn("not a valid .torrent", reason)

    def test_missing_file_rejected(self):
        os.unlink(self.path)
        reason = validate_torrent_body(self.path) or ""
        self.assertTrue(reason, "expected a rejection reason")
        self.assertIn("cannot read", reason)


class WorkerWiringStaticTests(unittest.TestCase):
    """The worker must capture response metadata and validate after streaming."""

    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "backend" / "routers" / "downloads.py").read_text(encoding="utf-8")

    def test_on_open_captures_response_metadata(self):
        self.assertIn('state["content_type"]', self.source)
        self.assertIn('state["content_disposition"]', self.source)

    def test_validation_runs_after_streaming_and_raises(self):
        self.assertIn("_looks_like_torrent(", self.source)
        self.assertIn("_validate_torrent_body(", self.source)
        # The reason must surface as a task error, not a silent completion.
        self.assertIn("raise RuntimeError(reason)", self.source)


if __name__ == "__main__":
    unittest.main()