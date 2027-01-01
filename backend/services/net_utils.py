"""Small network helpers shared by routers (no third-party deps)."""

import logging
import re

logger = logging.getLogger("ethos-nas.services.net_utils")


def port_is_listening(port: int) -> bool:
    """True when a LISTEN socket exists on `port`, parsed from /proc/net/tcp{,6}.

    Reading /proc needs no privileges; `psutil.net_connections()` raises
    AccessDenied for the unprivileged service user.
    """
    hex_port = f"{port:04X}"
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, "r", encoding="utf-8", errors="replace") as fh:
                next(fh, None)  # header row
                for line in fh:
                    parts = line.split()
                    if len(parts) < 4 or parts[3] != "0A":  # 0A = LISTEN
                        continue
                    if parts[1].rsplit(":", 1)[-1] == hex_port:
                        return True
        except OSError:
            continue
    return False


def classify_interface(name: str) -> dict:
    """Return classification for a network interface name.

    Heuristic based on common Linux naming conventions, no external deps.
    Returns {'kind': 'physical'|'bond'|'vlan'|'bridge'|'virtual'|'loopback',
             'virtual': bool}
    """
    kind = "physical"
    virtual = False
    if name == "lo":
        kind = "loopback"
        virtual = True
    elif name.startswith("veth"):
        kind = "virtual"
        virtual = True
    elif name.startswith("docker") or name.startswith("br-") or name.startswith("virbr"):
        kind = "bridge"
        virtual = True
    elif name.startswith("bond"):
        kind = "bond"
        virtual = False
    elif "." in name:
        # VLAN interface like eth0.10, eno1.100
        kind = "vlan"
        virtual = False
    elif re.match(r"^(eth|en[opsx]|ens|eno|enp|enx|wl|wlan|wwan|wlp)\d*$", name):
        kind = "physical"
        virtual = False
    else:
        # Unknown names are treated as virtual to be safe
        kind = "virtual"
        virtual = True
    return {"kind": kind, "virtual": virtual}
