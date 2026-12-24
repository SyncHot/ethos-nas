"""Host-port allocation for package UIs.

A package ships a **signed static compose file**, so its published host port
cannot be edited at install time — and that port is often already taken on a
real NAS (another compose project, a dev server, a leftover container). EthOS
embeds the package UI from that port, so a collision used to end the install
with a raw ``Bind for 127.0.0.1:3000 failed: port is already allocated`` after
the files were already deployed.

Instead of failing, the installer **remaps the host side only**:

1. pick a free port (preferring the requested one),
2. write ``docker-compose.override.yml`` next to the package compose file with
   ``ports: !override`` (Compose ≥ 2.24 replaces the list instead of appending),
3. store the effective port in the package record so the window iframe, the
   package proxy and health probes all use it.

The container keeps listening on its own port; only the published one changes.
"""

from __future__ import annotations

import errno
import json
import logging
import socket
import subprocess
from pathlib import Path
from typing import Iterable, Optional

import yaml

logger = logging.getLogger("ethos-nas.services.package_ports")

OVERRIDE_NAME = "docker-compose.override.yml"
#: How far to scan above the requested port before giving up.
SCAN_LIMIT = 60


#: Ports below this need CAP_NET_BIND_SERVICE; EthOS runs as the unprivileged
#: `ethos-nas` service user, so a bind probe there cannot tell "free" from
#: "held by root" for them (#352).
PRIVILEGED_PORT_LIMIT = 1024


def _listening_ports() -> set[int]:
    """TCP ports with a LISTEN socket, parsed from `/proc/net/tcp{,6}`.

    The unprivileged fallback for the bind probe: the kernel exposes every
    listening socket regardless of which user owns it, so this answers "is
    anything holding the port" without binding it. State `0A` is TCP_LISTEN.
    """
    ports: set[int] = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            logger.debug("cannot read %s for the port listener check", path, exc_info=True)
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4 or parts[3] != "0A":
                continue
            try:
                ports.add(int(parts[1].rsplit(":", 1)[1], 16))
            except (IndexError, ValueError):
                continue
    return ports


def port_free(port: int) -> bool:
    """True when nothing on the host holds `port` on the wildcard address.

    Docker publishes on 0.0.0.0 by default, so a listener bound to 127.0.0.1
    (a dev server) still makes the bind fail — hence the wildcard probe.

    EthOS runs as the unprivileged `ethos-nas` service user, so binding a
    port < 1024 fails with EACCES even when nothing holds it (#352: every
    mail-server install died on "Port 25 is already used"). For privileged
    ports the probe falls back to a listener check over `/proc/net/tcp{,6}`;
    a genuinely taken port still reports busy (and `port_owner` names it).
    """
    if not 1 <= int(port) <= 65535:
        return False
    port = int(port)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("0.0.0.0", port))
    except OSError as exc:
        if exc.errno == errno.EACCES and port < PRIVILEGED_PORT_LIMIT:
            return port not in _listening_ports()
        return False
    return True


def _docker_ps_port_matches(chunk: str, port: int) -> bool:
    """Whether a `docker ps` port mapping chunk publishes host `port`.

    Docker prints exact ports (`0.0.0.0:8095->8095/tcp`) but also ranges
    (`0.0.0.0:18190-18194->18190-18194/tcp`, e.g. VMM) and IPv6 bindings
    (`[::]:18190-18194->...`). Compare only the host-side spec.
    """
    host = (chunk.split("->", 1)[0] or "").strip()
    if not host:
        return False
    host = host.split("/", 1)[0]
    spec = host.rsplit(":", 1)[-1]
    start, sep, end = spec.partition("-")
    try:
        low = int(start)
        high = int(end) if sep else low
    except ValueError:
        return False
    return low <= port <= high


def port_owner(port: int) -> str:
    """Container publishing `port`, for a readable conflict message."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("docker ps probe failed for the port lookup", exc_info=True)
        return ""
    if proc.returncode != 0:
        return ""
    for line in (proc.stdout or "").splitlines():
        name, _, ports = line.partition("\t")
        for chunk in ports.split(","):
            if _docker_ps_port_matches(chunk, port):
                return name.strip()
    return ""


def port_owner_project(port: int, name: str = "") -> str:
    """Compose project label of the container publishing `port`.

    EthOS runs every package compose project with ``-p <pkg_id>``, so a
    container labelled with the package's own id is a container that an
    update/restart is about to recreate. The installer may ignore such a port
    during its preflight instead of treating the package as blocked by itself.
    Empty string means unknown, not a container, or no compose label.
    """
    owner = name or port_owner(port)
    if not owner:
        return ""
    try:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{json .Config.Labels}}", owner],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("docker inspect probe failed for the port project lookup", exc_info=True)
        return ""
    if proc.returncode != 0:
        return ""
    try:
        labels = json.loads((proc.stdout or "").strip() or "{}")
    except ValueError:
        return ""
    if not isinstance(labels, dict):
        return ""
    return str(labels.get("com.docker.compose.project") or "")


def reserved_ports(pkg_id: str) -> set[int]:
    """Host ports the *other* installed packages claim, so two installs cannot
    pick the same remapped port.

    Every declared service port of the other records (``ui``/``healthcheck`` for
    compose packages, ``python`` for venv packages) plus every recorded
    ``port_remap.reserved`` entry is off limits for this one.
    """
    from backend.services import packages_store  # local import: avoid a load-time cycle

    reserved: set[int] = set()
    for record in packages_store.load_installed():
        if str(record.get("id")) == pkg_id:
            continue
        for section in ("ui", "healthcheck", "python"):
            try:
                port = int((record.get(section) or {}).get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            if port:
                reserved.add(port)
        for port in (record.get("port_remap") or {}).get("reserved") or []:
            try:
                reserved.add(int(port))
            except (TypeError, ValueError):
                continue
    return reserved


def allocate_port(preferred: int, *, reserved: Iterable[int] = (), limit: int = SCAN_LIMIT) -> int:
    """First free port at or above `preferred`, skipping already-reserved ones.

    `reserved` holds the ports other installed packages claim, so two installs
    started back-to-back cannot both see the same port as free.
    """
    taken = {int(p) for p in reserved if p}
    start = max(1, int(preferred or 1))
    for candidate in range(start, min(65535, start + limit) + 1):
        if candidate in taken:
            continue
        if port_free(candidate):
            return candidate
    raise ValueError(f"No free port within {limit} of {start}")


def _split_spec(spec) -> Optional[tuple[str, str]]:
    """(host, container) for a short-syntax port mapping, else None."""
    if not isinstance(spec, str):
        return None
    parts = spec.split(":")
    if len(parts) < 2:
        return None
    return parts[-2], parts[-1]


def remap_spec(spec, old: int, new: int):
    """Return `spec` with its published port `old` replaced by `new` (or `spec`).

    Handles the short syntax (`"3000:3000"`, `"127.0.0.1:3000:3000"`), the long
    syntax (`{published: 3000, target: 3000}`) and leaves anything else alone.
    """
    if isinstance(spec, dict):
        published = str(spec.get("published") or "")
        if published == str(old):
            return {**spec, "published": str(new)}
        return spec
    split = _split_spec(spec)
    if not split or split[0] != str(old):
        return spec
    parts = spec.rsplit(":", 2)
    parts[-2] = str(new)
    return ":".join(parts)


def _emit_spec(spec) -> str:
    if isinstance(spec, dict):
        keys = ("host_ip", "published", "target", "protocol")
        body = ", ".join(f'{k}: "{spec[k]}"' for k in keys if spec.get(k) not in (None, ""))
        return "{" + body + "}"
    return f'"{spec}"'


def _emit_extra(extra: dict) -> list[str]:
    """Service-level additions (devices, group_add, runtime, deploy) as YAML lines."""
    if not extra:
        return []
    dumped = yaml.safe_dump(extra, sort_keys=False, default_flow_style=False)
    return [f"    {line}" if line.strip() else line for line in dumped.rstrip("\n").splitlines()]


def build_override(compose: dict, mapping: dict[int, int], extra: Optional[dict] = None) -> str:
    """Compose override text for one package.

    `mapping` remaps the published ports (`ports: !override`, Compose >= 2.24,
    replaces the base list). `extra` is the GPU section from
    `services/package_gpu.fragment()` and is applied to every service — a
    package ships one service, and a media server must see the render node
    regardless of which service does the transcoding. Returns "" when there is
    neither a changed port nor an addition, so a plain package never gets an
    override file.
    """
    services = (compose or {}).get("services") or {}
    blocks: list[str] = []
    extra_lines = _emit_extra(extra or {})
    for name, service in services.items():
        ports = (service or {}).get("ports") or []
        changed = False
        rendered: list[str] = []
        for spec in ports:
            new_spec = spec
            for old, new in mapping.items():
                new_spec = remap_spec(new_spec, old, new)
            if new_spec != spec:
                changed = True
            rendered.append(_emit_spec(new_spec))
        if not changed and not extra_lines:
            continue
        block = [f"  {name}:"]
        if changed:
            block.append("    ports: !override")
            block.extend(f"      - {line}" for line in rendered)
        block.extend(extra_lines)
        blocks.append("\n".join(block) + "\n")
    if not blocks:
        return ""
    header = (
        "# Generated by EthOS: host port re-map and/or GPU passthrough for this\n"
        "# package. Do not edit — the installer rewrites it on the next update.\n"
    )
    return header + "services:\n" + "".join(blocks)


def override_path(package_dir: Path) -> Path:
    return Path(package_dir) / OVERRIDE_NAME


def write_override(package_dir: Path, text: str) -> Path:
    """Persist (or drop) the override file for a package directory."""
    path = override_path(package_dir)
    if not text:
        if path.exists():
            path.unlink()
            logger.info("Removed stale port override %s", path)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    logger.info("Wrote port override %s", path)
    return path
