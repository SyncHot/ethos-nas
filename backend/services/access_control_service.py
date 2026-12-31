"""EthOS NAS — Access Control service (UFW + failed logins + manual bans).

Wraps `ufw` and the system auth logs for the "Firewall & Access Control"
dashboard.

Privilege model
---------------
The uvicorn server runs as a dedicated unprivileged service user (e.g.
`ethos-nas`, see setup_scripts/setup_service.sh).
UFW refuses *all* commands (including `ufw status`) when not root, so
privileged commands are executed via `sudo -n` and require a restricted
NOPASSWD sudoers rule — see `setup_scripts/setup_service.sh`.

Manual bans
-----------
Manual IP bans are stored as UFW `deny from <ip>` rules tagged with the
comment `ethos-ban` so they survive reboots and are easy to list/remove
without touching the user's own rules.
"""

import gzip
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from backend.config import settings
from backend.services import json_store

logger = logging.getLogger("ethos-nas.services.access_control_service")

UFW_BIN = shutil.which("ufw") or "/usr/sbin/ufw"

# Comment tags marking rules created by the ban features. Manual bans use
# `ethos-ban`; the auto-ban engine tags its own rules so the two can be listed
# and expired independently.
BAN_COMMENT = "ethos-ban"
AUTOBAN_COMMENT = "ethos-autoban"
BAN_COMMENT_TOKENS = frozenset({BAN_COMMENT, AUTOBAN_COMMENT})
#: Rules that let the NAS's own Docker bridge subnets reach host services. Docker
#: hands out 192.168.x/20 once 172.17–172.31 is used up, so a container there (the
#: WireGuard package: peers are SNAT-ed to the container) looks *external* to the
#: default-deny input policy and a VPN peer cannot reach sshd.
DOCKER_COMMENT = "ethos-docker"
DOCKER_RECONCILE_SECONDS = 300
#: TCP ports the host's Docker bridge subnets may reach (issue #28). A container
#: is no longer trusted with *every* host port — only these. 22 = ssh over a
#: WireGuard tunnel (the known victim case), 445 = Samba, 9000 = the EthOS API.
#: The operator can extend the list through the Firewall app / `PUT
#: /api/security/docker-ports`; package health ports are opt-in, not defaults.
DEFAULT_DOCKER_PORTS = [22, 445, 9000]
MAX_DOCKER_PORTS = 32
DOCKER_PORTS_STORE_NAME = "security_docker_ports.json"

_DOCKER_PORTS_STORE = None


def _docker_ports_store():
    """Lazy `<DATA_DIR>/security_docker_ports.json` store (json_store v1)."""
    global _DOCKER_PORTS_STORE
    if _DOCKER_PORTS_STORE is None:
        _DOCKER_PORTS_STORE = json_store.get(
            settings.DATA_DIR / DOCKER_PORTS_STORE_NAME,
            lambda: {"ports": list(DEFAULT_DOCKER_PORTS)},
            version=1,
        )
    return _DOCKER_PORTS_STORE


def docker_allow_ports() -> list[int]:
    """TCP ports the host's Docker bridge subnets may reach.

    Falls back to `DEFAULT_DOCKER_PORTS` when the store is missing, corrupt or
    holds nothing valid — a broken store must never narrow the firewall to zero.
    """
    raw = None
    try:
        state = _docker_ports_store().load()
        if isinstance(state, dict):
            raw = state.get("ports")
    except Exception:  # noqa: BLE001 — defensive; the fallback keeps rules sane
        logger.warning("firewall: docker ports store unreadable", exc_info=True)
    ports: list[int] = []
    for value in raw if isinstance(raw, list) else []:
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535 and port not in ports:
            ports.append(port)
    return ports or list(DEFAULT_DOCKER_PORTS)


def set_docker_allow_ports(ports) -> list[int]:
    """Validate and persist the Docker allow-port list (issue #28).

    Raises `RuntimeError` on invalid input (the router maps it to HTTP 400).
    """
    if not isinstance(ports, (list, tuple)) or not ports:
        raise RuntimeError("Provide at least one port")
    if len(ports) > MAX_DOCKER_PORTS:
        raise RuntimeError(f"At most {MAX_DOCKER_PORTS} ports")
    cleaned: list[int] = []
    for value in ports:
        try:
            port = int(value)
        except (TypeError, ValueError):
            raise RuntimeError(f"Invalid port: {value!r}") from None
        if not 1 <= port <= 65535:
            raise RuntimeError(f"Port out of range 1-65535: {port}")
        if port not in cleaned:
            cleaned.append(port)
    _docker_ports_store().save({"ports": cleaned})
    logger.info("firewall: docker allow ports set to %s", cleaned)
    return cleaned


SUDO_HINT = "Run setup_scripts/setup_service.sh as root to install the NOPASSWD rules."
# Stderr markers sudo prints when it needs a password. Kept as constants so the
# comparisons below stay plain identifier checks.
SUDO_PASSWORD_MARKER = "password is required"
SUDO_INTERACTIVE_MARKER = "interactive authentication"

_SYSLOG_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}

# udf status verbose: tokens that identify the action column
_UFW_VERBS = {"ALLOW", "DENY", "DROP", "REJECT", "LIMIT"}
_UFW_DIRS = {"IN", "OUT", "FWD"}

_ISO_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)")
_SYSLOG_TS_RE = re.compile(r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})")

# Auth-failure patterns. Every pattern exposes named groups `user` and `ip`
# (ssh uses the client address, PAM uses `rhost` which is empty for local
# console / web-UI logins).
_LOGIN_PATTERNS = (
    {
        "type": "password",
        "re": re.compile(r"Failed password for (?:invalid user )?(?P<user>\S+) from (?P<ip>\S+) port"),
    },
    {"type": "publickey", "re": re.compile(r"Failed publickey for (?P<user>\S+) from (?P<ip>\S+) port")},
    {"type": "invalid_user", "re": re.compile(r"Invalid user (?P<user>\S+) from (?P<ip>\S+)")},
    {
        "type": "max_attempts",
        "re": re.compile(
            r"maximum authentication attempts exceeded for (?:invalid user )?"
            r"(?P<user>\S+) from (?P<ip>\S+)"
        ),
    },
    # PAM failures cover web-UI / sudo / console logins, not just sshd.
    # Example: pam_unix(login:auth): authentication failure; logname= uid=0
    #          euid=0 tty= ruser= rhost=192.168.1.5  user=admin
    {
        "type": "pam",
        "re": re.compile(r"pam_unix\([^)]*\): authentication failure;.*?rhost=(?P<ip>\S*)\s+user=(?P<user>\S+)"),
    },
)


# ── Privilege helpers ──


def _run(cmd: list, timeout: int = 15) -> str:
    """Run a command, prefixing `sudo -n` when not root.

    Raises RuntimeError with the stderr message (plus a hint when sudo
    rejected the command because no NOPASSWD rule exists).
    """
    if os.geteuid() != 0 and cmd and cmd[0] != "sudo":
        cmd = ["sudo", "-n"] + cmd
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out: {' '.join(cmd)}") from exc
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        err_low = err.lower()
        if SUDO_PASSWORD_MARKER in err_low or SUDO_INTERACTIVE_MARKER in err_low:
            raise RuntimeError(f"{err} — {SUDO_HINT}")
        raise RuntimeError(err)
    return result.stdout.strip()


def _run_bytes(cmd: list, timeout: int = 15) -> bytes:
    """Like `_run` but returns raw stdout bytes (gz logs must not be decoded)."""
    if os.geteuid() != 0 and cmd and cmd[0] != "sudo":
        cmd = ["sudo", "-n"] + cmd
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out: {' '.join(cmd)}") from exc
    if result.returncode != 0:
        err = (result.stderr or result.stdout or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(err or f"{cmd[0]} exited with {result.returncode}")
    return result.stdout


_WARNED_PATHS: set[str] = set()


def _warn_unreadable(path: Path, exc: Exception) -> None:
    """Log an unreadable log file once per process (it is polled every 5 s)."""
    key = str(path)
    if key in _WARNED_PATHS:
        return
    _WARNED_PATHS.add(key)
    logger.warning(
        "cannot read %s (%s) — falling back to journald; run setup_scripts/setup_service.sh to grant log access",
        path,
        exc,
    )


def _read_file(path: Path, max_bytes: int = 2 * 1024 * 1024) -> str:
    """Read up to `max_bytes` (tail) of a log file, transparently for .gz.

    Falls back to `sudo cat` when the file is not readable by the current
    user (e.g. the server user is not in the `adm` group). `.gz` content is
    decompressed here — `zcat` is *not* in the sudoers allow-list, so
    `sudo cat` + gzip is the only path that works for rotated logs.
    Returns "" when the file cannot be read at all; callers then fall back
    to journald.
    """
    try:
        if path.name.endswith(".gz"):
            # gzip streams cannot seek backwards cheaply; read all, keep tail
            with gzip.open(path, "rb") as fh:
                raw = fh.read()
        else:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                raw = fh.read()
    except PermissionError:
        try:
            raw = _run_bytes(["cat", str(path)])
            if path.name.endswith(".gz"):
                raw = gzip.decompress(raw)
        except (RuntimeError, OSError, EOFError) as exc:
            _warn_unreadable(path, exc)
            return ""
    except (OSError, EOFError):
        return ""
    partial = len(raw) > max_bytes
    data = raw[-max_bytes:] if partial else raw
    lines = data.decode("utf-8", errors="replace").splitlines()
    if partial:
        # First line may be a partial line if we started mid-file
        lines = lines[1:] if len(lines) > 1 else []
    return "\n".join(lines)


# ── Timestamp parsing ──


def _parse_log_ts(line: str, now: datetime) -> datetime | None:
    """Parse a leading ISO-8601 or syslog timestamp; None when unparseable."""
    m = _ISO_TS_RE.match(line)
    if m:
        try:
            dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    m = _SYSLOG_TS_RE.match(line)
    if not m:
        return None
    month, day, hh, mm, ss = m.groups()
    dt = now.replace(
        year=now.year,
        month=_SYSLOG_MONTHS[month],
        day=int(day),
        hour=int(hh),
        minute=int(mm),
        second=int(ss),
        microsecond=0,
    )
    # Syslog has no year: assume current year, previous if that's in the future
    if dt > now + timedelta(hours=12):
        dt = dt.replace(year=now.year - 1)
    return dt


# ── UFW ──


def ufw_installed() -> bool:
    return Path(UFW_BIN).exists() or shutil.which("ufw") is not None


def _ufw(args: list, timeout: int = 15) -> str:
    return _run([UFW_BIN] + args, timeout=timeout)


def _parse_ufw_status(output: str) -> dict:
    enabled = "Status: active" in output
    logging_on = bool(re.search(r"^Logging:\s*on", output, re.MULTILINE))
    defaults = {}
    m = re.search(r"^Default:\s*(.+)$", output, re.MULTILINE)
    if m:
        for part in m.group(1).split(","):
            bits = part.strip().split()
            if len(bits) >= 2:
                defaults[bits[-1].strip("()")] = bits[0]
    rules = []
    for line in output.splitlines():
        s = line.strip()
        if not s or s.startswith(("Status:", "Logging:", "Default:", "New profiles:")):
            continue
        # Skip the column header rows: "To  Action  From" and the dash separator
        if not s.replace("-", "").replace(" ", "").replace(":", ""):
            continue
        if s.startswith(("To", "Chain")):
            continue
        # `ufw status numbered` prefixes every rule with "[ 12]"; strip it so
        # the same parser handles both output styles.
        stripped = re.sub(r"^\[\s*\d+\]\s*", "", s)
        s = stripped
        comment = ""
        if "#" in s:
            idx = s.index("#")
            comment = s[idx + 1 :].strip()
            s = s[:idx].rstrip()
        ipv6 = "(v6)" in s
        s = s.replace("(v6)", " ")
        parts = s.split()
        if len(parts) < 3:
            continue
        i = 1
        action = ""
        direction = ""
        if i < len(parts) and parts[i] in _UFW_VERBS:
            action = parts[i].lower()
            i += 1
            if i < len(parts) and parts[i] in _UFW_DIRS:
                direction = parts[i].lower()
                i += 1
        from_part = " ".join(parts[i:]).strip()
        rules.append(
            {
                # 1-based rule number as used by `ufw delete <num>` — numbering is
                # derived from the listing order, so it must never skip a rule.
                "num": len(rules) + 1,
                "to": parts[0],
                "action": action or "allow",
                "direction": direction,
                "from": from_part or "Anywhere",
                "ipv6": ipv6,
                "comment": comment,
            }
        )
    return {"enabled": enabled, "logging": logging_on, "defaults": defaults, "rules": rules}


def ufw_status() -> dict:
    """Parse `ufw status verbose` into {enabled, logging, defaults, rules[]}."""
    out = _ufw(["status", "verbose"])
    return _parse_ufw_status(out)


def _validate_ip_or_cidr(value: str) -> str:
    try:
        net = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as exc:
        raise RuntimeError(f"Invalid IP address or CIDR: {value!r}") from exc
    if net.prefixlen == 0:
        # `ufw deny from 0.0.0.0/0` would lock every client out, including
        # this web UI — always refuse a whole-address-space rule.
        raise RuntimeError(f"Refusing {value!r}: a /0 network blocks all traffic")
    return value.strip()


def _validate_port_range(port: str) -> str:
    m = re.fullmatch(r"(\d+)(?::(\d+))?", port or "")
    if not m:
        raise RuntimeError(f"Invalid port or port range: {port!r}")
    start = int(m.group(1))
    end = int(m.group(2) or m.group(1))
    if not (1 <= start <= 65535 and 1 <= end <= 65535 and start <= end):
        raise RuntimeError(f"Invalid port or port range: {port!r}")
    return port


def _sanitize_comment(comment: str) -> str:
    """Validate a UFW rule comment (shown by `ufw status` and used as a tag).

    Spaces are allowed (subprocess gets an argv list, no shell), but quotes,
    backslashes and control characters are rejected — they would corrupt
    /etc/ufw/user.rules. Invalid input raises instead of being dropped
    silently, which used to make typed comments disappear without a hint.
    """
    text = (comment or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_.:, -]{1,64}", text):
        raise RuntimeError(
            "Invalid comment: use up to 64 characters from letters, digits, spaces, dot, comma, colon, _ and -"
        )
    return text


def _rule_signature(rule: dict) -> tuple:
    return (rule["to"], rule["action"], rule["direction"], rule["from"], rule["ipv6"], rule["comment"])


def ufw_add_rule(
    action: str = "allow",
    protocol: str = "tcp",
    port: str = "",
    source: str = "",
    comment: str = "",
    position: int | None = None,
) -> int:
    """Add a UFW rule. Returns the 1-based rule number of the new rule.

    `position=1` prepends the rule (`ufw insert 1 …`). Ban rules must be
    prepended: UFW evaluates rules in order, so a `deny from <ip>` appended
    after a broad `allow 443/tcp` would never match.
    """
    if position is not None and (not isinstance(position, int) or not 1 <= position <= 9999):
        raise RuntimeError(f"Invalid rule position: {position!r}")
    action = (action or "allow").lower()
    if action == "drop":
        # `ufw drop` is not a valid verb; UFW's equivalent is `deny` (DROP).
        action = "deny"
    if action not in ("allow", "deny", "reject", "limit"):
        raise RuntimeError(f"Invalid action: {action!r} (use allow|deny|reject|limit)")
    protocol = (protocol or "tcp").lower()
    if protocol not in ("tcp", "udp", "any", "icmp"):
        raise RuntimeError(f"Invalid protocol: {protocol!r} (use tcp|udp|any|icmp)")
    port = (port or "").strip()
    if port:
        _validate_port_range(port)
    source = _validate_ip_or_cidr((source or "").strip()) if (source or "").strip() else ""
    comment = _sanitize_comment(comment)

    before = [_rule_signature(r) for r in _read_rules_safe()]

    cmd = [action]
    if protocol == "icmp":
        # UFW has no `port/icmp` syntax — ICMP is a protocol, not a port.
        if port:
            raise RuntimeError("ICMP rules cannot specify a port")
        cmd.extend(["proto", "icmp"])
    elif source and port:
        # UFW 0.36 rejects `allow <port>/<proto> from <src>` with "Wrong number
        # of arguments" — with a source the port must follow
        # `from … to any port … proto …` (issue #392, confirmed via ufw --dry-run).
        cmd.extend(["from", source, "to", "any", "port", port])
        if protocol != "any":
            cmd.extend(["proto", protocol])
    else:
        spec = ""
        if port and protocol != "any":
            spec = f"{port}/{protocol}"
        elif port:
            spec = port
        if spec:
            cmd.append(spec)
        if source:
            cmd.extend(["from", source])
    if comment:
        cmd.extend(["comment", comment])
    if position is not None:
        cmd = ["insert", str(position)] + cmd
    # NB: no `--force` here — ufw 0.36.x rejects global options before
    # allow/deny/reject/limit ("Invalid syntax"); rule adds don't prompt anyway.
    _ufw(cmd, timeout=20)

    # Locate the new rule: UFW inserts rules by its own ordering rules, so
    # "the last one" is not reliable — compare the listing before/after.
    updated = _read_rules_safe()
    after = [_rule_signature(r) for r in updated]
    for idx in range(min(len(before), len(after))):
        if before[idx] != after[idx]:
            return updated[idx]["num"]
    if len(updated) > len(before):
        return updated[min(len(before), len(updated) - 1)]["num"]
    if updated:
        return updated[-1]["num"]
    logger.warning("ufw add rule: could not determine the new rule number for %s", cmd)
    return 0


def ufw_delete_rule(num: int) -> None:
    if not isinstance(num, int) or not (1 <= num <= 9999):
        raise RuntimeError(f"Invalid rule number: {num}")
    _ufw(["--force", "delete", str(num)], timeout=20)


def _read_rules_safe() -> list[dict]:
    """Rules from `ufw status`, or [] when UFW cannot be queried."""
    try:
        return ufw_status()["rules"]
    except RuntimeError as exc:
        logger.warning("ufw rules unreadable: %s", exc)
        return []


# Baseline allow rules ensured before `ufw enable` so that enabling the
# firewall never locks out web UI / app access. (Historically UFW was
# enabled with an empty ruleset → default-deny-incoming dropped port 443
# and remote phone login stopped working until UFW was disabled again.)
def detect_lan_subnet() -> str:
    """Public wrapper around the best-effort LAN detection (assumes /24)."""
    return _detect_lan_subnet()


def detect_lan_subnet_v6() -> str:
    """Public wrapper around best-effort IPv6 LAN prefix detection (assumes /64)."""
    return _detect_lan_subnet_v6()


def _detect_lan_subnet() -> str:
    """Best-effort detection of the host's LAN subnet (assumes /24)."""
    try:
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # no packet sent; selects default-route iface
        ip = s.getsockname()[0]
        s.close()
        return f"{ip.rsplit('.', 1)[0]}.0/24"
    except Exception:
        # Conservative RFC1918 default; the UI lets the operator edit it.
        return "192.168.1.0/24"


def _detect_lan_subnet_v6() -> str:
    """Best-effort detection of the host's IPv6 LAN prefix (assumes /64)."""
    try:
        import socket
        import netifaces

        # Prefer the interface with a default route
        gateways = netifaces.gateways()
        # netifaces' stub declares a list; at runtime it is the documented dict
        # {"default": {AF_INET: ..., AF_INET6: ...}, ...}.
        default_v6 = None
        if isinstance(gateways, dict):
            defaults = gateways.get("default")
            if isinstance(defaults, dict):
                default_v6 = defaults.get(netifaces.AF_INET6)
        if default_v6:
            iface = default_v6[1]
        else:
            # fallback: first interface with IPv6 addr
            addrs = netifaces.ifaddresses
            # find first non-loopback
            for iface in netifaces.interfaces():
                if iface.startswith("lo"):
                    continue
                if netifaces.AF_INET6 in addrs(iface):
                    break
            else:
                iface = None

        if iface:
            if netifaces.AF_INET6 in netifaces.ifaddresses(iface):
                for addr_info in netifaces.ifaddresses(iface)[netifaces.AF_INET6]:
                    ip = addr_info.get("addr")
                    if ip and not ip.startswith("fe80") and not ip.startswith("::1"):
                        # strip last 4 hextets for /64
                        parts = ip.split(":")
                        if len(parts) >= 3:
                            prefix = ":".join(parts[:3]) + "::/64"
                            return prefix
        # fallback
        return "fd00::/64"
    except Exception:
        # Fallback ULA
        return "fd00::/64"


def _decode_rule_comment(value: str) -> str:
    """UFW writes comments hex-encoded (`comment=6574686f73…`) in user.rules."""
    try:
        return bytes.fromhex(value).decode("utf-8", "replace")
    except ValueError:
        return value


def _user_rules_entries() -> list[dict]:
    """`{comment, source}` for every configured `ufw-user-input … ACCEPT` rule.

    `ufw status` hides user rules while UFW is inactive, so the rules file is the
    only complete source of truth for "which rules exist and what are they tagged".
    """
    entries: list[dict] = []
    for name in ("/etc/ufw/user.rules", "/etc/ufw/user6.rules"):
        try:
            raw = _run(["cat", name])
        except RuntimeError as exc:
            logger.debug("cannot read %s: %s", name, exc)
            continue
        comment = ""
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("### tuple ###"):
                match = re.search(r"comment=([0-9a-fA-F]+)\s*$", stripped)
                comment = _decode_rule_comment(match.group(1)) if match else ""
                continue
            if stripped.startswith("###"):
                comment = ""
                continue
            if stripped.startswith("-A ufw-user-input") and "-j ACCEPT" in stripped:
                source = re.search(r"(?:^|\s)-s (\S+)", stripped)
                # A rule that names a protocol/port only opens that port, so it must
                # not be treated as "this whole subnet is already allowed".
                any_port = not re.search(r"(?:^|\s)(?:-p|--dport|--dports)(?:\s|=)", stripped)
                dports = re.findall(r"--dports?\s+(\S+)", stripped)
                ports = sorted({p for group in dports for p in group.split(",") if p.isdigit()})
                entries.append(
                    {
                        "comment": comment,
                        "source": source.group(1) if source else "",
                        "any_port": any_port,
                        "ports": ports,
                    }
                )
                comment = ""
    return entries


def _existing_rule_comments() -> set:
    """Comments of all configured UFW rules.

    While UFW is inactive `ufw status` hides user rules, so also scan
    /etc/ufw/user.rules directly (via sudo when needed)."""
    comments = set()
    try:
        st = ufw_status()
        comments.update(r["comment"] for r in st["rules"])
    except RuntimeError as exc:
        logger.warning("ufw status unavailable while checking baseline rules: %s", exc)
    for name in ("/etc/ufw/user.rules", "/etc/ufw/user6.rules"):
        try:
            raw = _run(["cat", name])
            comments.update(re.findall(r'--comment\s+"([^"]+)"', raw))
            comments.update(
                _decode_rule_comment(match) for match in re.findall(r"comment=([0-9a-fA-F]+)\s*$", raw, re.M)
            )
        except RuntimeError as exc:
            # Expected when the NOPASSWD allow-list predates this feature —
            # the duplicate check then falls back to `ufw status` only.
            logger.debug("cannot read %s: %s", name, exc)
    return comments


def ufw_ensure_baseline_rules() -> list[str]:
    """Idempotently add baseline allow rules (tagged by comment).

    Returns the comments of the rules that were actually added."""
    existing = _existing_rule_comments()
    baseline = [
        # (action, protocol, port, source, comment)
        ("allow", "tcp", "443", "", "ethos-web"),  # openresty: web UI + Photos API
        ("allow", "tcp", "9000", "", "ethos-api"),  # direct backend access
        ("allow", "any", "", _detect_lan_subnet(), "ethos-lan"),  # trusted LAN stays open
    ]
    added = []
    for action, protocol, port, source, comment in baseline:
        if comment not in existing:
            ufw_add_rule(action=action, protocol=protocol, port=port, source=source, comment=comment)
            added.append(comment)
    # IPv6 mirrors
    lan_v6 = _detect_lan_subnet_v6()
    baseline_v6 = [
        ("allow", "tcp", "443", "", "ethos-web-v6"),
        ("allow", "tcp", "9000", "", "ethos-api-v6"),
        ("allow", "any", "", lan_v6, "ethos-lan-v6"),
    ]
    for action, protocol, port, source, comment in baseline_v6:
        if comment not in existing:
            # Use --ipv6 flag if ufw supports it; fallback to normal add which may affect both stacks
            try:
                # Try adding with explicit IPv6 targeting via source (UFW will create v6 rule)
                ufw_add_rule(action=action, protocol=protocol, port=port, source=source, comment=comment)
                added.append(comment)
            except Exception:
                # ignore
                pass
    return added


def _docker_subnets() -> set[str]:
    """IPv4 bridge subnets of this host's Docker networks (best effort).

    Blocking (docker-py) — call it through `asyncio.to_thread` from async code.
    """
    try:
        import docker as docker_sdk

        client = docker_sdk.from_env()
        networks = client.networks.list()
    except Exception:  # docker missing, socket denied, engine down
        logger.warning("firewall: cannot list Docker networks", exc_info=True)
        return set()

    subnets: set[str] = set()
    for network in networks:
        attrs = getattr(network, "attrs", None) or {}
        if str(attrs.get("Driver") or "") != "bridge":
            # macvlan/ipvlan put containers on the LAN (no SNAT, their own IPs),
            # host/none have no subnet of their own.
            continue
        for cfg in (attrs.get("IPAM") or {}).get("Config") or []:
            subnet = str(cfg.get("Subnet") or "").strip()
            if not subnet:
                continue
            # Keep both IPv4 and IPv6 subnets; IPv6 contains ':'.
            try:
                parsed = ipaddress.ip_network(subnet, strict=False)
            except ValueError:
                logger.warning("firewall: ignoring a malformed Docker subnet %r", subnet)
                continue
            if parsed.is_loopback:
                continue
            # IPv4 minimal prefix check, IPv6 allow any reasonable prefix
            if parsed.version == 4 and parsed.prefixlen < 8:
                continue
            subnets.add(str(parsed))
    return subnets


def ufw_ensure_docker_rules() -> list[str]:
    """Allow the host's own Docker subnets to reach a fixed set of host ports.

    Docker assigns `192.168.x/20` once `172.17–172.31` is exhausted. A container
    on such a network is treated as *external* by the UFW default-deny input
    policy, so its traffic to host ports dies — the WireGuard package is the known
    case (peers are SNAT-ed to the container subnet, so `ssh` from a phone over the
    tunnel is dropped even though the tunnel is up).

    Per (subnet, port) pair (issue #28): one `allow from <subnet> to any port <p>
    proto tcp` rule per configured port instead of a blanket all-ports allow, so a
    compromised container can only reach the documented admin ports. Legacy
    blanket `ethos-docker` rules are removed on the next reconcile (migration).

    Idempotent and minimal: adds only the pairs that no other allow rule already
    covers (a hand-written `allow from 172.16.0.0/12` stays the single rule) and
    drops `ethos-docker` rules for networks that no longer exist, ports that left
    the list, or redundant blanket rules. Returns the "subnet:port" pairs added.
    """
    wanted = _docker_subnets()
    ports = docker_allow_ports()
    entries = _user_rules_entries()
    own: set[tuple[str, tuple[str, ...]]] = set()
    for entry in entries:
        if entry["comment"] != DOCKER_COMMENT:
            continue
        raw_ports = entry.get("ports") or []
        own.add((str(entry["source"]), tuple(str(p) for p in raw_ports)))
    if not wanted and not own:
        return []

    def _network(value: str):
        try:
            return ipaddress.ip_network(value, strict=False)
        except ValueError:
            return None

    # Subnets another rule already allows (with any comment) need no rule of ours;
    # if that rule disappears the next reconcile adds them back.
    covered = [
        net
        for net in (
            _network(entry["source"])
            for entry in entries
            if entry["comment"] != DOCKER_COMMENT and entry.get("any_port")
        )
        if net is not None
    ]

    def _is_covered(value: str) -> bool:
        net = _network(value)
        if net is None:
            return False
        for other in covered:
            if net.version != other.version:
                continue
            if net.prefixlen >= other.prefixlen and net.network_address in other:
                return True
        return False

    wanted_ports = {str(port) for port in ports}
    added: list[str] = []
    for subnet in sorted(wanted):
        if _is_covered(subnet):
            logger.debug("firewall: Docker subnet %s is already allowed", subnet)
            continue
        for port in ports:
            if (subnet, (str(port),)) in own:
                continue
            try:
                ufw_add_rule(action="allow", protocol="tcp", port=str(port), source=subnet, comment=DOCKER_COMMENT)
            except Exception:  # one bad subnet must not abort the firewall change
                logger.error("firewall: could not allow Docker subnet %s port %s", subnet, port, exc_info=True)
                continue
            logger.info("firewall: allowed Docker subnet %s to port %s/tcp (%s)", subnet, port, DOCKER_COMMENT)
            added.append(f"{subnet}:{port}")

    removed = 0
    for subnet, rule_ports in sorted(own):
        keep = subnet in wanted and not _is_covered(subnet) and bool(rule_ports) and set(rule_ports) <= wanted_ports
        if keep:
            continue
        # A legacy blanket rule (no port) is removed as a whole; per-port rules
        # are deleted with their exact spec so sibling ports survive.
        tails: list[list[str]] = []
        if rule_ports:
            tails = [["to", "any", "port", port, "proto", "tcp"] for port in rule_ports]
        else:
            tails = [[]]
        for tail in tails:
            try:
                _ufw(["delete", "allow", "from", subnet] + tail, timeout=20)
            except Exception:  # rule already gone or ufw unavailable
                logger.error(
                    "firewall: could not remove the stale Docker subnet rule %s%s",
                    subnet,
                    f":{tail[6]}" if tail else "",
                    exc_info=True,
                )
                continue
            removed += 1
        logger.info(
            "firewall: removed the Docker subnet rule %s%s",
            subnet,
            f" ({', '.join(rule_ports)})" if rule_ports else " (blanket)",
        )
    if added or removed:
        invalidate_block_cache()
    return added


_docker_rules_at = 0.0


def maybe_ensure_docker_rules(min_interval: int = DOCKER_RECONCILE_SECONDS) -> list[str]:
    """Reconcile the Docker subnet rules at most once per `min_interval`.

    Called from the background firewall sweeper so a package installed after the
    firewall was enabled gets its subnet allowed without the operator toggling
    UFW off and on again. Never raises.
    """
    global _docker_rules_at
    now = time.monotonic()
    if now - _docker_rules_at < min_interval:
        return []
    _docker_rules_at = now
    if not ufw_installed():
        return []
    try:
        if not ufw_status()["enabled"]:
            return []
    except RuntimeError as exc:
        logger.debug("firewall: ufw status unavailable for the docker reconcile: %s", exc)
        return []
    return ufw_ensure_docker_rules()


def ufw_set_enabled(enabled: bool) -> None:
    if enabled:
        ufw_ensure_baseline_rules()
        ufw_ensure_docker_rules()
    _ufw(["--force", "enable" if enabled else "disable"], timeout=20)
    invalidate_block_cache()


def ufw_set_logging(enabled: bool) -> None:
    """Enable/disable UFW packet logging (writes `UFW BLOCK` kernel events)."""
    _ufw(["logging", "on" if enabled else "off"], timeout=20)
    invalidate_block_cache()


# ── Failed logins ──


def _auth_log_files() -> list[Path]:
    base = Path("/var/log/auth.log")
    files = []
    if base.exists():
        files.append(base)
    try:
        rotated = sorted(Path("/var/log").glob("auth.log.[0-9]*"), reverse=True)
    except OSError:
        rotated = []
    files.extend(rotated)
    return files


def _journal_auth_since(cutoff: datetime) -> str:
    """journald fallback for auth logs (allowed by the NOPASSWD sudoers rule).

    Tries the ssh units first, then the sshd syslog identifiers (sshd-session
    on systemd >= 255). Returns "" when journald is unavailable.
    """
    since = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    base = [
        "journalctl",
        "--since",
        since,
        "--no-pager",
        "-o",
        "short-iso",
        "-n",
        "20000",
    ]  # `-n` bounds 3-day windows to the newest 20k entries
    for extra in (["-u", "ssh", "-u", "sshd"], ["SYSLOG_IDENTIFIER=sshd", "SYSLOG_IDENTIFIER=sshd-session"]):
        try:
            out = _run(base + extra, timeout=20)
        except RuntimeError as exc:
            logger.warning("failed logins: journalctl fallback failed: %s", exc)
            continue
        if out.strip():
            return out
    return ""


def get_failed_logins(hours: int = 24, limit: int = 50) -> dict:
    """Parse auth logs for failed login attempts (sshd + PAM).

    Returns {total_events, by_ip: [{ip, count, users: {user: n}, last_ts}],
    events: [{ts, ip, user, type}] (newest first, capped at `limit` when > 0)}.
    """
    if hours <= 0 or hours > 24 * 365:
        hours = 24
    now = datetime.now()
    cutoff = now - timedelta(hours=hours)
    seen: dict[tuple, dict] = {}

    def _add(ts: datetime, ip: str, user: str, etype: str) -> None:
        key = (ts, ip, user)
        if key in seen:
            return
        ev = {"ts": ts, "ip": ip, "user": user, "type": etype}
        seen[key] = ev

    def _scan(content: str) -> None:
        for line in content.splitlines():
            ts = _parse_log_ts(line, now)
            if ts is None or ts < cutoff:
                continue
            for pattern in _LOGIN_PATTERNS:
                m = pattern["re"].search(line)
                if m:
                    _add(ts, m.group("ip"), m.group("user"), pattern["type"])
                    break

    readable = False
    for path in _auth_log_files():
        content = _read_file(path)
        if not content:
            continue
        readable = True
        _scan(content)
    if not readable:
        # No readable auth.log (journal-only system, or service user without
        # log access) — journald is the only remaining source.
        _scan(_journal_auth_since(cutoff))

    # Aggregate per IP (local/console attempts have no source address)
    per_ip: dict[str, dict] = {}
    for ev in seen.values():
        if not ev["ip"]:
            continue
        entry = per_ip.setdefault(
            ev["ip"],
            {
                "ip": ev["ip"],
                "count": 0,
                "users": {},
                "last_ts": ev["ts"],
            },
        )
        entry["count"] += 1
        entry["users"][ev["user"]] = entry["users"].get(ev["user"], 0) + 1
        if ev["ts"] > entry["last_ts"]:
            entry["last_ts"] = ev["ts"]
    by_ip = sorted(per_ip.values(), key=lambda e: (-e["count"], -e["last_ts"].timestamp()))
    for entry in by_ip:
        entry["last_ts"] = entry["last_ts"].isoformat()

    events = sorted(seen.values(), key=lambda e: e["ts"], reverse=True)
    return {
        "total_events": len(seen),
        "by_ip": by_ip,
        "events": [
            {
                "ts": e["ts"].isoformat(),
                "ip": e["ip"],
                "user": e["user"],
                "type": e["type"],
            }
            for e in (events[:limit] if limit > 0 else [])
        ],
    }


# ── Firewall block log (UFW BLOCK kernel events) ──

# Common destination ports → human-readable service names for "what they hit"
_PORT_NAMES = {
    20: "ftp-data",
    21: "ftp",
    22: "ssh",
    23: "telnet",
    25: "smtp",
    53: "dns",
    80: "http",
    110: "pop3",
    111: "rpcbind",
    135: "msrpc",
    139: "netbios",
    143: "imap",
    443: "https",
    445: "smb",
    587: "smtp",
    1433: "mssql",
    1521: "oracle",
    3306: "mysql",
    3389: "rdp",
    5432: "postgres",
    5900: "vnc",
    6379: "redis",
    8080: "http-alt",
    8443: "https-alt",
    9100: "prometheus",
    27017: "mongodb",
}

_ICMP_TYPES = {0: "echo-reply", 3: "unreachable", 5: "redirect", 8: "echo-request (ping)", 11: "rate-limit"}

_UFW_BLOCK_KV_RE = re.compile(r"(\w+)=(\S+)")


def _kernel_log_files() -> list[Path]:
    """Files where UFW BLOCK kernel events land, newest first.

    Prefers the kern.log family; falls back to syslog* only when no
    kern.log exists (avoids double-counting — rsyslog writes netfilter
    messages to both on many systems).
    """
    base = Path("/var/log/kern.log")
    if not base.exists():
        base = Path("/var/log/syslog")
    files: list[Path] = []
    if base.exists():
        files.append(base)
        try:
            rotated = sorted(Path("/var/log").glob(f"{base.name}.[0-9]*"), reverse=True)
        except OSError:
            rotated = []
        files.extend(rotated)
    return files


def _is_external_ip(ip: str) -> bool:
    """True for public (non-RFC1918/loopback/multicast/link-local) addresses."""
    try:
        addr = ipaddress.ip_address(ip.split("/")[0])
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_multicast or addr.is_link_local or addr.is_reserved)


def _journal_kernel_since(cutoff: datetime) -> str:
    """journald fallback for `UFW BLOCK` events (kernel ring buffer)."""
    try:
        return _run(
            [
                "journalctl",
                "-k",
                "--since",
                cutoff.strftime("%Y-%m-%d %H:%M:%S"),
                "--no-pager",
                "-o",
                "short-iso",
                "-n",
                "20000",
            ],
            timeout=20,
        )
    except RuntimeError as exc:
        logger.warning("firewall log: journald fallback failed: %s", exc)
        return ""


# The Intrusion tab polls every 5 s; parsing up to 2 MB × N rotated logs each
# time is wasteful, especially when several browser tabs are open.
_BLOCK_CACHE_TTL = 5.0
_BLOCK_CACHE: dict[tuple, tuple[float, dict]] = {}


def invalidate_block_cache() -> None:
    """Drop cached `UFW BLOCK` results (called after rule changes)."""
    _BLOCK_CACHE.clear()


def get_firewall_blocks(
    hours: int = 24, limit: int = 50, external_only: bool = False, ufw_state: dict | None = None
) -> dict:
    """Parse `UFW BLOCK` kernel log events (dropped/rejected packets).

    Returns {total_events, logging_enabled, by_ip: [{ip, count, ports,
    first_ts, last_ts}], events: [{ts, ip, dst, proto, sport, dport,
    service, iface}]} — events newest-first, capped at `limit` when > 0.
    """
    if hours <= 0 or hours > 24 * 365:
        hours = 24
    cache_key = (hours, limit, external_only)
    cached = _BLOCK_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0]) < _BLOCK_CACHE_TTL:
        return cached[1]

    now = datetime.now()
    cutoff = now - timedelta(hours=hours)
    events: list[dict] = []

    def _scan(content: str) -> None:
        for line in content.splitlines():
            if "UFW BLOCK" not in line:
                continue
            ts = _parse_log_ts(line, now)
            if ts is None or ts < cutoff:
                continue
            kv = dict(_UFW_BLOCK_KV_RE.findall(line))
            src = kv.get("SRC", "")
            if not src:
                continue
            proto = kv.get("PROTO", "").lower()
            dport = kv.get("DPT", "")
            service = ""
            if proto in ("icmp", "icmpv6"):
                service = _ICMP_TYPES.get(
                    int(kv["TYPE"]) if kv.get("TYPE", "").isdigit() else -1, f"type={kv.get('TYPE', '?')}"
                )
            elif dport.isdigit():
                service = _PORT_NAMES.get(int(dport), "")
            events.append(
                {
                    "ts": ts,
                    "ip": src,
                    "dst": kv.get("DST", ""),
                    "proto": proto or "?",
                    "sport": kv.get("SPT", ""),
                    "dport": dport,
                    "service": service,
                    "iface": kv.get("IN", ""),
                }
            )

    readable = False
    for path in _kernel_log_files():
        content = _read_file(path)
        if not content:
            continue
        readable = True
        _scan(content)
    if not readable:
        # No log file at all, or none the service user may read (kern.log is
        # root:adm 0640) — the kernel journal is the only remaining source.
        # Without this fallback the Intrusion tab silently reported "no
        # blocked packets" on systems where the service user is not in `adm`.
        _scan(_journal_kernel_since(cutoff))

    if external_only:
        events = [e for e in events if _is_external_ip(e["ip"])]

    # Aggregate per source IP
    per_ip: dict[str, dict] = {}
    for ev in events:
        entry = per_ip.setdefault(
            ev["ip"],
            {
                "ip": ev["ip"],
                "count": 0,
                "ports": {},
                "first_ts": ev["ts"],
                "last_ts": ev["ts"],
            },
        )
        entry["count"] += 1
        if ev["dport"] or ev["service"]:
            key = f"{ev['proto']}:{ev['dport'] or '?'}"
            ports = entry["ports"]
            ports[key] = ports.get(key, 0) + 1
        if ev["ts"] < entry["first_ts"]:
            entry["first_ts"] = ev["ts"]
        if ev["ts"] > entry["last_ts"]:
            entry["last_ts"] = ev["ts"]
    by_ip = sorted(per_ip.values(), key=lambda e: (-e["count"], -e["last_ts"].timestamp()))
    for entry in by_ip:
        # ports: {"tcp:22": n} → [{port, proto, service, count}] with names
        named = []
        for key, n in sorted(entry["ports"].items(), key=lambda kv: -kv[1]):
            pproto, _, pnum = key.partition(":")
            name = _PORT_NAMES.get(int(pnum), "") if pnum.isdigit() else ""
            named.append({"port": pnum or "?", "proto": pproto, "service": name, "count": n})
        entry["ports"] = named
        entry["first_ts"] = entry["first_ts"].isoformat()
        entry["last_ts"] = entry["last_ts"].isoformat()

    events.sort(key=lambda e: e["ts"], reverse=True)
    if ufw_state is None:
        try:
            ufw_state = ufw_status()
        except RuntimeError:
            ufw_state = None
    result = {
        "total_events": len(events),
        # `logging_known` distinguishes "logging is off" from "UFW state could
        # not be read" — the UI must not claim logging is off in the latter case.
        "logging_known": ufw_state is not None,
        "logging_enabled": bool(ufw_state.get("logging", False)) if ufw_state else False,
        "by_ip": by_ip[:50],
        "events": [{**e, "ts": e["ts"].isoformat()} for e in (events[:limit] if limit > 0 else [])],
    }
    _BLOCK_CACHE.clear()  # keep a single entry — the UI polls one query at a time
    _BLOCK_CACHE[cache_key] = (time.monotonic(), result)
    return result


# ── Manual IP bans (UFW rules tagged `ethos-ban`) ──


def _normalize_ip(value: str) -> str:
    """Canonical form for comparisons: host addresses lose their /32 or /128.

    UFW prints single hosts as `1.2.3.4` or `1.2.3.4/32` depending on version
    and rule source, so bans must be compared after normalisation — otherwise
    the same address can be banned twice and "unban" matches nothing.
    """
    try:
        net = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError:
        return value.strip()
    if net.num_addresses == 1:
        return str(net.network_address)
    return str(net)


def _first_ip(from_part: str) -> str:
    for token in (from_part or "").replace(",", " ").split():
        try:
            ipaddress.ip_network(token, strict=False)
        except ValueError:
            continue
        return _normalize_ip(token)
    return ""


def list_bans(rules: list[dict] | None = None) -> list[dict]:
    """List ban rules (manual `ethos-ban` and auto `ethos-autoban`).

    Raises RuntimeError when UFW cannot be queried — silently returning []
    made a broken sudo configuration look like "no bans" (and the UI then
    offered to re-ban already banned IPs).
    """
    if rules is None:
        rules = ufw_status()["rules"]
    bans = []
    for idx, r in enumerate(rules or []):
        tokens = r["comment"].split()
        tag = next((t for t in tokens if t in BAN_COMMENT_TOKENS), None)
        if tag:
            bans.append(
                {
                    "num": r.get("num", idx + 1),
                    "ip": _first_ip(r["from"]) or r["from"],
                    "kind": "auto" if tag == AUTOBAN_COMMENT else "manual",
                    "comment": tag,
                }
            )
    return bans


def ban_ip(ip: str, comment: str = BAN_COMMENT) -> dict:
    """Ban an IP by adding a tagged UFW deny rule. Idempotent per IP.

    Bans are prepended (`ufw insert 1`) so they win over broad allow rules
    such as the baseline `allow 443/tcp from anywhere`.
    """
    if comment not in BAN_COMMENT_TOKENS:
        raise RuntimeError(f"Invalid ban tag: {comment!r}")
    ip = _validate_ip_or_cidr(ip)
    key = _normalize_ip(ip)
    for b in list_bans():
        if _normalize_ip(b["ip"]) == key:
            return {"num": b["num"], "ip": ip, "already_banned": True}
    # `protocol="any"` → `ufw deny from <ip>` (all protocols). Banning only
    # tcp left UDP/ICMP traffic from the offender untouched.
    num = ufw_add_rule(action="deny", protocol="any", source=ip, comment=comment, position=1)
    return {"num": num, "ip": ip}


def ban_ips(ips: list[str]) -> dict:
    """Ban multiple IPs (tagged UFW deny rules). Per-IP results, keeps going on errors."""
    existing = {_normalize_ip(b["ip"]) for b in list_bans()}
    results: list[dict] = []
    errors: list[dict] = []
    for raw in ips:
        try:
            ip = _validate_ip_or_cidr(raw)
        except RuntimeError as exc:
            errors.append({"ip": str(raw), "error": str(exc)})
            continue
        key = _normalize_ip(ip)
        if key in existing:
            results.append({"ip": ip, "already_banned": True})
            continue
        try:
            num = ufw_add_rule(action="deny", protocol="any", source=ip, comment=BAN_COMMENT, position=1)
            existing.add(key)
            results.append({"ip": ip, "num": num})
        except Exception as exc:  # noqa: BLE001 — report per-IP, keep going
            errors.append({"ip": ip, "error": str(exc)})
    return {
        "results": results,
        "errors": errors,
        "banned": sum(1 for r in results if not r.get("already_banned")),
        "already": sum(1 for r in results if r.get("already_banned")),
    }


def unban_ip(ip: str) -> int:
    """Remove all manual ban rules for an IP. Returns number removed."""
    ip = _validate_ip_or_cidr(ip)
    key = _normalize_ip(ip)
    removed = 0
    # Bounded: every iteration removes one rule by number, but a rule whose
    # number keeps shifting (or a no-op delete) must not spin forever.
    for _ in range(100):
        targets = [b for b in list_bans() if _normalize_ip(b["ip"]) == key]
        if not targets:
            break
        ufw_delete_rule(min(b["num"] for b in targets))
        removed += 1
    else:
        logger.warning("unban %s: stopped after 100 deletions — check UFW rules manually", ip)
    return removed


# ── Firewall schedules & service profiles ──

SCHEDULE_STORE_NAME = "security_firewall_schedules.json"
SCHEDULE_COMMENT_PREFIX = "ethos-sched-"

_SERVICE_PROFILES = {
    "wireguard": [
        {"action": "allow", "protocol": "udp", "port": "51820", "source": "", "comment": "service-wireguard"},
    ],
    "vmm-console": [
        {"action": "allow", "protocol": "tcp", "port": "5900", "source": "", "comment": "service-vmm-console"},
    ],
    "mail": [
        {"action": "allow", "protocol": "tcp", "port": "25", "source": "", "comment": "service-mail-smtp"},
        {"action": "allow", "protocol": "tcp", "port": "587", "source": "", "comment": "service-mail-smtps"},
        {"action": "allow", "protocol": "tcp", "port": "993", "source": "", "comment": "service-mail-imaps"},
    ],
}

_schedule_store = None

def _schedule_store_obj():
    global _schedule_store
    if _schedule_store is None:
        _schedule_store = json_store.get(
            settings.DATA_DIR / SCHEDULE_STORE_NAME,
            lambda: {"schedules": []},
            version=1,
        )
    return _schedule_store

def load_firewall_schedules():
    store = _schedule_store_obj()
    data = store.load()
    return data.get("schedules", []) if isinstance(data, dict) else []

def save_firewall_schedules(schedules):
    store = _schedule_store_obj()
    store.save({"schedules": schedules})

def _parse_window_schedule(sched):
    enabled = bool(sched.get("enabled", True))
    if not enabled:
        return None
    start = sched.get("start")
    end = sched.get("end")
    if not start or not end:
        return None
    try:
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
    except Exception:
        return None
    return datetime.strptime(f"{sh:02d}:{sm:02d}", "%H:%M").time(), datetime.strptime(f"{eh:02d}:{em:02d}", "%H:%M").time()

def _is_window_active(start_t, end_t, now):
    cur = now.time()
    if start_t <= end_t:
        return start_t <= cur < end_t
    # overnight
    return cur >= start_t or cur < end_t

def _cron_matches(expr, now):
    # Minimal cron matcher for minute hour day month dow
    try:
        from backend.services.cron_schedule import parse as cron_parse
        spec = cron_parse(expr)
        # check if now matches spec
        from backend.services.cron_schedule import _matches
        return _matches(spec, now)
    except Exception:
        return False

def is_schedule_active(sched, now=None):
    if now is None:
        now = datetime.now()
    if not sched.get("enabled", True):
        return False
    s_type = sched.get("type", "window")
    if s_type == "window":
        window = _parse_window_schedule(sched.get("schedule", {}))
        if not window:
            return False
        start_t, end_t = window
        return _is_window_active(start_t, end_t, now)
    if s_type == "cron":
        expr = sched.get("schedule", {}).get("cron")
        if not expr:
            return False
        return _cron_matches(expr, now)
    return False

def get_service_profile(name):
    return list(_SERVICE_PROFILES.get(name, []))

def _schedule_rule_comment(sched_id):
    return f"{SCHEDULE_COMMENT_PREFIX}{sched_id}"

def apply_firewall_schedule(sched, preview=False):
    # Build rules from profile or inline rules
    profile_name = sched.get("profile")
    inline_rules = sched.get("rules", [])
    if profile_name:
        rules = get_service_profile(profile_name)
    else:
        rules = inline_rules
    if not rules:
        return {"changed": [], "removed": []}
    comment = _schedule_rule_comment(sched["id"])
    # Ensure rules exist when active, remove when inactive
    active = is_schedule_active(sched)
    changed = []
    removed = []
    # snapshot for rollback
    snapshot = []
    try:
        current_rules = ufw_status()["rules"]
    except Exception:
        current_rules = []
    existing_nums = [r["num"] for r in current_rules if r.get("comment") == comment]
    snapshot.extend(existing_nums)
    if active:
        for rule_def in rules:
            # check if already present
            sig = (
                rule_def.get("to", ""),
                rule_def.get("action", "allow"),
                rule_def.get("direction", ""),
                rule_def.get("from", ""),
                False,
                comment,
            )
            # simplified existence check via comment
            present = any(r.get("comment") == comment and r.get("to") == rule_def.get("port", "") for r in current_rules)
            if not present:
                if not preview:
                    num = ufw_add_rule(
                        action=rule_def.get("action", "allow"),
                        protocol=rule_def.get("protocol", "tcp"),
                        port=rule_def.get("port", ""),
                        source=rule_def.get("source", ""),
                        comment=comment,
                    )
                    changed.append(num)
                else:
                    changed.append({"would_add": rule_def})
    else:
        # remove scheduled rules
        for r in current_rules:
            if r.get("comment") == comment:
                if not preview:
                    ufw_delete_rule(r["num"])
                    removed.append(r["num"])
                else:
                    removed.append({"would_remove": r["num"]})
    return {"changed": changed, "removed": removed, "snapshot": snapshot, "active": active}

def preview_effective_rules():
    try:
        current = ufw_status()["rules"]
    except Exception:
        current = []
    schedules = load_firewall_schedules()
    effective = [r for r in current]
    for sched in schedules:
        if is_schedule_active(sched):
            profile_name = sched.get("profile")
            rules = get_service_profile(profile_name) if profile_name else sched.get("rules", [])
            for rd in rules:
                effective.append({
                    "num": None,
                    "to": rd.get("port", ""),
                    "action": rd.get("action", "allow"),
                    "direction": "",
                    "from": rd.get("source", ""),
                    "ipv6": False,
                    "comment": _schedule_rule_comment(sched["id"]),
                    "schedule_id": sched["id"],
                })
    return {"current": current, "effective": effective, "schedules_active": [s["id"] for s in schedules if is_schedule_active(s)]}

def rollback_firewall_schedule(sched_id):
    # Simple rollback: remove all rules with schedule comment
    try:
        current_rules = ufw_status()["rules"]
    except Exception:
        current_rules = []
    comment = _schedule_rule_comment(sched_id)
    removed = 0
    for r in current_rules:
        if r.get("comment") == comment:
            ufw_delete_rule(r["num"])
            removed += 1
    return {"removed": removed}
