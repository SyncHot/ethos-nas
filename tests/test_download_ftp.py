#!/usr/bin/env python3
"""FTP/FTPS transfer engine tests (ethos-nas#168) — local fixture FTP server.

Covers the built-in FTP engine: full download, SIZE, REST resume, the
REST-refused clean restart, pause/cancel keeping the `.part`, unknown-SIZE
servers, and the PASV bounce guard (a server advertising a private data
address must not redirect the data channel).

Run:  .venv/bin/python tests/test_download_ftp.py
"""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.download_ftp import (  # noqa: E402
    GuardedFTP,
    ImplicitFTPS,
    parse_ftp_url,
    stream_from_ftp,
)
from backend.services.download_transfer import part_path  # noqa: E402

_failures = 0


def check(name, ok, detail=""):
    global _failures
    if not ok:
        _failures += 1
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


class FtpFixtureServer:
    """Minimal threaded plain-FTP server for transfer tests.

    Serves an in-memory file dict over the real PASV data-channel flow.
    Knobs mirror server quirks the engine must survive: no SIZE support,
    refused REST, and a PASV response advertising a different (private) IP —
    the bounce scenario the engine must not fall for.
    """

    def __init__(self, files: dict[str, bytes], *, size=True, rest=True, pasv_ip=None):
        self.files = files
        self._size = size
        self._rest = rest
        # IP advertised in PASV responses (default: the real listener). The
        # data port is always the real one — only the address may lie.
        self._pasv_ip = pasv_ip
        self.commands: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._running = True
        threading.Thread(target=self._serve, daemon=True).start()

    def stop(self):
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self):
        while self._running:
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        rest_offset = 0
        data_listener = None
        f = conn.makefile("rb")

        def send(line: str):
            conn.sendall((line + "\r\n").encode())

        try:
            send("220 ethos-ftp-fixture ready")
            while self._running:
                raw = f.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                cmd, _, arg = line.partition(" ")
                cmd = cmd.upper()
                self.commands.append(f"{cmd} {arg}".strip())
                if cmd == "USER":
                    send("331 Need password")
                elif cmd == "PASS":
                    send("230 Logged in")
                elif cmd == "SYST":
                    send("215 UNIX Type: L8")
                elif cmd == "TYPE":
                    send("200 Type set")
                elif cmd == "PWD":
                    send('257 "/"')
                elif cmd == "SIZE":
                    name = arg.strip().strip('"')
                    if self._size and name in self.files:
                        send(f"213 {len(self.files[name])}")
                    else:
                        send("550 Not found")
                elif cmd == "PASV":
                    data_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    data_listener.bind(("127.0.0.1", 0))
                    data_listener.listen(1)
                    dport = data_listener.getsockname()[1]
                    adv_ip = self._pasv_ip or "127.0.0.1"
                    a, b, c, d = adv_ip.split(".")
                    p1, p2 = divmod(dport, 256)
                    send(f"227 Entering Passive Mode ({a},{b},{c},{d},{p1},{p2})")
                elif cmd == "EPSV":
                    data_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    data_listener.bind(("127.0.0.1", 0))
                    data_listener.listen(1)
                    dport = data_listener.getsockname()[1]
                    send(f"229 Entering Extended Passive Mode (|||{dport}|)")
                elif cmd == "REST":
                    try:
                        new_offset = max(int(arg), 0)
                    except ValueError:
                        new_offset = 0
                    if self._rest:
                        rest_offset = new_offset
                        send(f"350 Restarting at {rest_offset}")
                    else:
                        # Refused REST must not move the offset — a real server
                        # keeps serving from the last accepted position.
                        send("500 REST not understood")
                elif cmd == "RETR":
                    name = arg.strip().strip('"')
                    if name not in self.files:
                        send("550 Not found")
                        if data_listener is not None:
                            try:
                                data_listener.close()
                            except OSError:
                                pass
                            data_listener = None
                        continue
                    data = self.files[name][rest_offset:]
                    rest_offset = 0
                    if data_listener is None:
                        send("425 Can't open data connection")
                        continue
                    send("150 Opening data connection")
                    try:
                        conn_d, _addr = data_listener.accept()
                        for i in range(0, len(data), 65536):
                            conn_d.sendall(data[i : i + 65536])
                            time.sleep(0.001)
                        conn_d.close()
                    except OSError:
                        pass  # client cancelled mid-stream — the .part stays
                    finally:
                        try:
                            data_listener.close()
                        except OSError:
                            pass
                        data_listener = None
                    send("226 Transfer complete")
                elif cmd == "QUIT":
                    send("221 Bye")
                    break
                else:
                    send("500 Command not understood")
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def main() -> int:
    print("download_ftp — URL parsing")
    spec = parse_ftp_url("ftp://files.example.org/pub/big.bin")
    check("ftp default port 21", spec["port"] == 21 and not spec["implicit_tls"], str(spec))
    spec = parse_ftp_url("ftps://files.example.org/pub/big.bin")
    check("ftps defaults to implicit TLS on 990", spec["port"] == 990 and spec["implicit_tls"], str(spec))
    spec = parse_ftp_url("ftps://files.example.org:2121/pub/big.bin")
    check("ftps with explicit port → explicit AUTH TLS", spec["port"] == 2121 and not spec["implicit_tls"], str(spec))
    spec = parse_ftp_url("ftp://files.example.org/a%20b.bin")
    check("percent-decoded remote path", spec["path"] == "/a b.bin", spec["path"])
    check("empty path becomes /", parse_ftp_url("ftp://h/")["path"] == "/")
    for bad in ("http://x.test/a", "ftp:///nohost", "ftp://h:99999/x", "magnet:?xt=x"):
        try:
            parse_ftp_url(bad)
            check(f"rejects {bad!r}", False, "accepted")
        except ValueError:
            check(f"rejects {bad!r}", True)

    print("download_ftp — PASV trust invariant")
    check(
        "PASV-advertised addresses are never trusted (no data-channel bounce)",
        GuardedFTP.trust_server_pasv_ipv4_address is False and ImplicitFTPS.trust_server_pasv_ipv4_address is False,
    )

    tmp = tempfile.mkdtemp(prefix="ethos-ftp-test-")
    payload = os.urandom(300_000)
    fixture = FtpFixtureServer({"/payload.bin": payload})
    url = f"ftp://127.0.0.1:{fixture.port}/payload.bin"
    try:
        print("download_ftp — full download + SIZE")
        target = os.path.join(tmp, "dl.bin")
        opens = []
        positions = []
        written = stream_from_ftp(
            url,
            {"dest": target},
            0,
            threading.Event(),
            on_chunk=positions.append,
            on_open=lambda s, l, h, p: opens.append((s, l, p)),
        )
        check("streamer returns the byte count", written == len(payload), str(written))
        check("final file has the served bytes", os.path.exists(target) and Path(target).read_bytes() == payload)
        check("no .part file is left behind", not os.path.exists(part_path(target)))
        check("on_open reports SIZE (200, total, 0)", opens and opens[0] == (200, len(payload), 0), str(opens))
        check(
            "on_chunk positions are monotonic to the full length",
            positions and positions[-1] == len(payload) and all(b >= a for a, b in zip(positions, positions[1:])),
        )
        check(
            "server saw TYPE I + SIZE + RETR",
            any(c.startswith("TYPE") for c in fixture.commands)
            and any(c.startswith("SIZE") for c in fixture.commands)
            and any(c.startswith("RETR") for c in fixture.commands),
        )

        print("download_ftp — REST resume")
        target2 = os.path.join(tmp, "resume.bin")
        with open(part_path(target2), "wb") as fh:
            fh.write(payload[:100_000])
        fixture.commands.clear()
        written = stream_from_ftp(url, {"dest": target2}, 100_000, threading.Event())
        check(
            "resumed download completes to the full file",
            written == len(payload) and Path(target2).read_bytes() == payload,
            str(written),
        )
        check("server received REST 100000", "REST 100000" in fixture.commands, str(fixture.commands))

        print("download_ftp — REST refused → clean restart")
        no_rest = FtpFixtureServer({"/payload.bin": payload}, rest=False)
        try:
            target3 = os.path.join(tmp, "noresume.bin")
            with open(part_path(target3), "wb") as fh:
                fh.write(payload[:100_000])
            written = stream_from_ftp(
                f"ftp://127.0.0.1:{no_rest.port}/payload.bin", {"dest": target3}, 100_000, threading.Event()
            )
            check(
                "refused REST restarts from zero and still completes",
                written == len(payload) and Path(target3).read_bytes() == payload,
                str(written),
            )
        finally:
            no_rest.stop()

        print("download_ftp — unknown SIZE streams to EOF")
        no_size = FtpFixtureServer({"/payload.bin": payload}, size=False)
        try:
            target4 = os.path.join(tmp, "nosize.bin")
            opens4 = []
            written = stream_from_ftp(
                f"ftp://127.0.0.1:{no_size.port}/payload.bin",
                {"dest": target4},
                0,
                threading.Event(),
                on_open=lambda s, l, h, p: opens4.append((s, l, p)),
            )
            check(
                "download completes without SIZE",
                written == len(payload) and Path(target4).read_bytes() == payload,
                str(written),
            )
            check("on_open reports unknown size (200, 0, 0)", opens4 and opens4[0] == (200, 0, 0), str(opens4))
        finally:
            no_size.stop()

        print("download_ftp — pause/cancel keeps the .part")
        stop = threading.Event()

        def _cancel_late(pos):
            if pos > 100_000:
                stop.set()

        target5 = os.path.join(tmp, "cancelled.bin")
        written = stream_from_ftp(url, {"dest": target5}, 0, stop, on_chunk=_cancel_late)
        check(
            "cancel stops early and keeps the partial",
            0 < written < len(payload) and os.path.exists(part_path(target5)) and not os.path.exists(target5),
            f"written={written}",
        )
        part_bytes = Path(part_path(target5)).read_bytes()
        check("partial bytes are a real prefix of the file", payload.startswith(part_bytes))
        # Resume the cancelled transfer — the engine must pick up where it stopped.
        written = stream_from_ftp(url, {"dest": target5}, len(part_bytes), threading.Event())
        check(
            "cancelled transfer resumes to completion",
            written == len(payload)
            and Path(target5).read_bytes() == payload
            and not os.path.exists(part_path(target5)),
            str(written),
        )

        print("download_ftp — PASV bounce guard (private advertised IP)")
        bouncer = FtpFixtureServer({"/payload.bin": payload}, pasv_ip="10.9.8.7")
        try:
            target6 = os.path.join(tmp, "bounce.bin")
            written = stream_from_ftp(
                f"ftp://127.0.0.1:{bouncer.port}/payload.bin", {"dest": target6}, 0, threading.Event()
            )
            check(
                "data channel ignores the advertised private IP and uses the control peer",
                written == len(payload) and Path(target6).read_bytes() == payload,
                str(written),
            )
        finally:
            bouncer.stop()

        print("download_ftp — missing file is a readable error")
        target7 = os.path.join(tmp, "missing.bin")
        try:
            stream_from_ftp(f"ftp://127.0.0.1:{fixture.port}/nope.bin", {"dest": target7}, 0, threading.Event())
            check("RETR 550 raises a readable RuntimeError", False, "no exception")
        except RuntimeError as exc:
            check("RETR 550 raises a readable RuntimeError", "RETR failed" in str(exc), str(exc))

        print("download_ftp — pre-set stop returns immediately")
        target8 = os.path.join(tmp, "never.bin")
        pre = threading.Event()
        pre.set()
        started = time.time()
        out = stream_from_ftp(url, {"dest": target8}, 0, pre)
        check(
            "pre-set stop event returns without writing",
            out == 0
            and not os.path.exists(target8)
            and not os.path.exists(part_path(target8))
            and time.time() - started < 5,
        )
    finally:
        fixture.stop()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{'FAIL' if _failures else 'OK'} — {_failures} failure(s)")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
