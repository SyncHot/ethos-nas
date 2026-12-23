#!/usr/bin/env python3
"""Privileged-port preflight probe for unprivileged installs (#352).

`port_free()` decided "free" by binding `0.0.0.0:<port>`. EthOS runs as the
non-root `ethos-nas` service user (no CAP_NET_BIND_SERVICE), so binding any
port < 1024 fails with EACCES even when nothing holds it — every package
publishing privileged ports (mail-server: 25/465/587/993) died in the install
preflight with a misleading "Port N is already used".

The probe now falls back to a listener check over `/proc/net/tcp{,6}` when the
bind fails with EACCES on a privileged port. These checks run **without root**:
the EACCES path is simulated by stubbing the socket bind, and the real-path
check simply picks a privileged port that has no LISTEN socket (as root the
bind succeeds anyway, so both users pass).

Run: .venv/bin/python tests/test_package_port_privileged.py
"""

import errno
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="ethos-port-priv-"))
os.environ.setdefault("ETHOS_DATA_DIR", str(TMP / "data"))
os.environ.setdefault("ETHOS_JWT_SECRET", "port-priv-secret")
sys.path.insert(0, str(ROOT))

from backend.services import package_ports  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


class _EaccesSocket:
    """Socket stub whose bind always fails with EACCES (errno 13)."""

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def bind(self, _addr):
        raise PermissionError(errno.EACCES, "Permission denied")


def main() -> int:
    (TMP / "data").mkdir(parents=True, exist_ok=True)

    # --- 1. the listener check sees real LISTEN sockets -----------------------
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        check(
            "_listening_ports sees a real listener",
            busy in package_ports._listening_ports(),
            f"port {busy} missing from the parsed /proc/net/tcp set",
        )

    # --- 2. EACCES on a privileged port falls back to the listener check ------
    orig_socket = package_ports.socket.socket
    try:
        package_ports.socket.socket = _EaccesSocket
        check(
            "EACCES on a free privileged port reports free (the #352 bug)",
            package_ports.port_free(993) is True,
        )
        fake = package_ports._listening_ports
        try:
            package_ports._listening_ports = lambda: {993}
            check(
                "EACCES on a genuinely held privileged port reports busy",
                package_ports.port_free(993) is False,
            )
        finally:
            package_ports._listening_ports = fake
        check(
            "EACCES on an unprivileged port still reports busy (no fallback)",
            package_ports.port_free(8080) is False,
        )
    finally:
        package_ports.socket.socket = orig_socket

    # --- 3. a really busy port still fails the bind probe ---------------------
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", 0))
        taken = sock.getsockname()[1]
        check("a held unprivileged port reports busy", package_ports.port_free(taken) is False)

    # --- 4. real path: a free privileged port passes as any user --------------
    listening = package_ports._listening_ports()
    candidate = next((p for p in range(900, 1024) if p not in listening), 0)
    if candidate:
        check(
            f"port_free({candidate}) is True on this host (privileged, no listener)",
            package_ports.port_free(candidate) is True,
        )
    else:
        check("a free privileged port exists to probe", False, "all of 900-1023 are listening")

    shutil.rmtree(TMP, ignore_errors=True)
    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
