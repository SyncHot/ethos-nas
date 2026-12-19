#!/usr/bin/env python3
"""Off-device notification delivery (#140) — service + router-policy tests.

No server needed: the delivery service is imported against a throwaway
ETHOS_DATA_DIR and both channels are exercised against local sinks (a minimal
SMTP conversation sink and an HTTP webhook sink). Covers:

- config validation + the SMTP password being encrypted at rest / masked in
  the API payload,
- source routing (`sources` list), the recursion guard and emit_event →
  dispatch integration,
- a failed delivery staying visible with error detail (delivery log),
- the router's admin-only policy for the delivery endpoints.

Run: .venv/bin/python tests/test_notification_delivery.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from types import SimpleNamespace
from typing import cast

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(tempfile.mkdtemp(prefix="ethos-notif-delivery-"))
os.environ["ETHOS_DATA_DIR"] = str(DATA_DIR)
sys.path.insert(0, str(ROOT))

from backend.services import notification_delivery as nd  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def _poll(predicate, timeout: float = 6.0) -> bool:
    """Bounded wait for an async delivery result — no long sleeps."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


# ── Sinks ────────────────────────────────────────────────────────────────────


class _WebhookSink(ThreadingHTTPServer):
    payloads: list


class _WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 — http.server naming
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        cast(_WebhookSink, self.server).payloads.append(json.loads(body.decode("utf-8")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # silence per-request logging
        pass


class _SMTPSink(ThreadingTCPServer):
    messages: list


class _SMTPHandler(StreamRequestHandler):
    """Minimal SMTP conversation: enough for smtplib with security=none."""

    def handle(self):
        # smtplib waits for the 220 greeting before it sends anything.
        self.wfile.write(b"220 sink ESMTP\r\n")
        self.wfile.flush()
        captured: list[bytes] = []
        in_data = False
        while True:
            line = self.rfile.readline()
            if not line:
                break
            if in_data:
                if line in (b".\r\n", b".\n"):
                    cast(_SMTPSink, self.server).messages.append(b"".join(captured))
                    captured = []
                    in_data = False
                    self.wfile.write(b"250 OK\r\n")
                else:
                    captured.append(line)
                continue
            upper = line.upper()
            if upper.startswith((b"EHLO", b"HELO")):
                self.wfile.write(b"250-sink\r\n250 OK\r\n")
            elif upper.startswith((b"MAIL", b"RCPT", b"RSET", b"NOOP")):
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith(b"DATA"):
                in_data = True
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
            elif upper.startswith(b"QUIT"):
                self.wfile.write(b"221 Bye\r\n")
                break
            else:
                self.wfile.write(b"250 OK\r\n")


def _start_webhook_sink() -> _WebhookSink:
    server = _WebhookSink(("127.0.0.1", 0), _WebhookHandler)
    server.payloads = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _start_smtp_sink() -> _SMTPSink:
    server = _SMTPSink(("127.0.0.1", 0), _SMTPHandler)
    server.messages = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ── Helpers ──────────────────────────────────────────────────────────────────


def _payload(smtp: dict | None = None, webhook: dict | None = None, sources: list[str] | None = None) -> dict:
    base_smtp = {
        "enabled": False,
        "host": "",
        "port": 587,
        "security": "starttls",
        "username": "",
        "password": "",
        "from_addr": "",
        "to_addrs": [],
    }
    base_hook = {"enabled": False, "url": "", "style": "telegram", "chat_id": ""}
    base_smtp.update(smtp or {})
    base_hook.update(webhook or {})
    return {"smtp": base_smtp, "webhook": base_hook, "sources": ["backup", "firewall"] if sources is None else sources}


def main() -> int:
    webhook_sink = _start_webhook_sink()
    smtp_sink = _start_smtp_sink()
    hook_url = f"http://127.0.0.1:{webhook_sink.server_address[1]}/hook"
    smtp_port = smtp_sink.server_address[1]

    try:
        # 1 — defaults + validation ------------------------------------------------
        cfg = nd.masked_config()
        check(
            "defaults: both channels disabled, no password",
            cfg["smtp"]["enabled"] is False and cfg["webhook"]["enabled"] is False and cfg["smtp"]["password"] == "",
            json.dumps(cfg["smtp"]),
        )

        for bad, label in [
            (_payload(smtp={"enabled": True}), "SMTP enabled without host"),
            (
                _payload(smtp={"enabled": True, "host": "h", "from_addr": "a", "to_addrs": ["b"], "security": "bogus"}),
                "invalid security",
            ),
            (_payload(webhook={"enabled": True, "url": "ftp://x", "style": "generic"}), "non-http webhook URL"),
            (_payload(webhook={"enabled": True, "url": hook_url, "style": "telegram"}), "telegram without chat_id"),
        ]:
            try:
                nd.save_config(bad)
                check(f"validation rejects {label}", False, "no error raised")
            except ValueError:
                check(f"validation rejects {label}", True)

        # 2 — password encrypted at rest + masked over the API ---------------------
        # No username: the sink does not advertise AUTH (login is not under test;
        # the password still exercises encrypt-at-rest + masking below).
        nd.save_config(
            _payload(
                smtp={
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": smtp_port,
                    "security": "none",
                    "password": "s3cr3t-pw",
                    "from_addr": "nas@test.pl",
                    "to_addrs": ["me@test.pl"],
                },
                webhook={"enabled": True, "url": hook_url, "style": "generic"},
                sources=["backup"],
            )
        )
        raw = (DATA_DIR / "notification_delivery.json").read_text(encoding="utf-8")
        check("SMTP password never sits in the store file as plaintext", "s3cr3t-pw" not in raw)
        masked = nd.masked_config()
        check(
            "masked config hides the password",
            masked["smtp"]["password"] == "********" and "s3cr3t-pw" not in json.dumps(masked),
        )

        # 3 — router admin-only policy ---------------------------------------------
        from fastapi import HTTPException, Request
        from backend.routers import notifications as nr

        anon = cast(Request, SimpleNamespace(state=SimpleNamespace(current_user={"username": "bob", "role": "user"})))
        try:
            nr.get_delivery_config(anon)
            check("non-admin cannot read the delivery config", False, "no 403")
        except HTTPException as exc:
            check("non-admin cannot read the delivery config", exc.status_code == 403)
        admin = cast(
            Request, SimpleNamespace(state=SimpleNamespace(current_user={"username": "root", "role": "admin"}))
        )
        try:
            out = nr.get_delivery_config(admin)
            check("admin reads the masked config", out["smtp"]["password"] == "********")
        except HTTPException as exc:
            check("admin reads the masked config", False, str(exc.detail))

        # 4 — emit_event → dispatch → webhook sink ---------------------------------
        from backend.services import notifications_service as nsvc

        nsvc.emit_event("success", "Backup completed", '"home" · 12 MB', source="backup")
        check(
            "routed event (source=backup) reaches the webhook",
            _poll(lambda: any(p.get("title") == "Backup completed" for p in webhook_sink.payloads)),
            json.dumps(webhook_sink.payloads[-3:]),
        )

        nsvc.emit_event("info", "Download completed", "ubuntu.iso", source="downloads")
        time.sleep(0.5)
        check(
            "unrouted source (downloads) is not forwarded",
            not any(p.get("title") == "Download completed" for p in webhook_sink.payloads),
        )

        nsvc.emit_event("error", "internal", "recursion guard", source="notifications")
        time.sleep(0.5)
        check(
            "source=notifications is never forwarded (recursion guard)",
            not any(p.get("title") == "internal" for p in webhook_sink.payloads),
        )

        # 5 — SMTP channel ----------------------------------------------------------
        nsvc.emit_event("success", "Backup finished", '"work" · 3 GB', source="backup")
        check(
            "routed event reaches the SMTP sink",
            _poll(lambda: any(b"Subject: [EthOS] Backup finished" in m for m in smtp_sink.messages)),
            repr(smtp_sink.messages[-1:])[:200],
        )

        # 6 — failed delivery stays visible with error detail ------------------------
        nd.save_config(
            _payload(
                smtp={
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": smtp_port,
                    "security": "none",
                    "from_addr": "nas@test.pl",
                    "to_addrs": ["me@test.pl"],
                },
                webhook={"enabled": True, "url": "http://127.0.0.1:1/hook", "style": "generic"},
                sources=["backup"],
            )
        )
        nsvc.emit_event("warning", "Disk almost full", "/mnt 95%", source="backup")
        check(
            "failed webhook delivery is recorded with error detail",
            _poll(
                lambda: any(
                    d["channel"] == "webhook" and not d["ok"] and d["error"] for d in nd.masked_config()["deliveries"]
                )
            ),
            json.dumps(nd.masked_config()["deliveries"][:3]),
        )

        # 7 — test sends --------------------------------------------------------------
        nd.save_config(
            _payload(
                webhook={"enabled": True, "url": hook_url, "style": "generic"},
                sources=["backup"],
            )
        )
        before = len(webhook_sink.payloads)
        res = nd.send_test("webhook")
        check("send_test(webhook) succeeds", res.get("ok") is True, json.dumps(res))
        check("test message arrived at the sink", _poll(lambda: len(webhook_sink.payloads) > before))
        check("send_test rejects an unknown channel", nd.send_test("carrier-pigeon").get("ok") is False)

    finally:
        webhook_sink.shutdown()
        smtp_sink.shutdown()
        shutil.rmtree(DATA_DIR, ignore_errors=True)

    failed = [name for name, ok, _detail in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
