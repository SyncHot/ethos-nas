"""EthOS NAS — Firewall & Access Control Router

REST:
# Updated for GeoIP support
- GET    /api/security/status               — aggregate security status
- GET    /api/security/ufw/rules            — list UFW rules
- POST   /api/security/ufw/rules            — add a UFW rule
- DELETE /api/security/ufw/rules/{num}      — delete a UFW rule by number
- GET    /api/security/docker-ports         — TCP ports Docker subnets may reach
- PUT    /api/security/docker-ports         — replace that port list (reconciles rules)
- POST   /api/security/ufw/enable           — enable UFW
- POST   /api/security/ufw/disable          — disable UFW
- GET    /api/security/failed-logins        — failed logins (?hours=&limit=)
- GET    /api/security/firewall-log         — UFW BLOCK events (?hours=&limit=&external=)
- POST   /api/security/ufw/logging          — enable/disable UFW logging (body {enabled})
- POST   /api/security/bans                 — manual ban (body {ip})
- POST   /api/security/bans/bulk            — ban multiple IPs (body {ips: [...]})
- GET    /api/security/bans                 — list manual bans
- DELETE /api/security/bans/{ip}            — remove manual ban
"""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from backend.routers.auth import require_admin
from backend.services import autoban_service, login_guard, geoip_service
from backend.services.access_control_service import (
    DEFAULT_DOCKER_PORTS,
    MAX_DOCKER_PORTS,
    SUDO_HINT,
    ban_ip,
    ban_ips,
    docker_allow_ports,
    get_failed_logins,
    list_bans,
    get_firewall_blocks,
    maybe_ensure_docker_rules,
    set_docker_allow_ports,
    ufw_add_rule,
    ufw_delete_rule,
    ufw_installed,
    ufw_set_enabled,
    ufw_set_logging,
    ufw_status,
    load_firewall_schedules,
    save_firewall_schedules,
    is_schedule_active,
    apply_firewall_schedule,
    preview_effective_rules,
    rollback_firewall_schedule,
    get_service_profile,
)

logger = logging.getLogger("ethos-nas.routers.access_control")
router = APIRouter(dependencies=[Depends(require_admin)])


class UfwRuleCreate(BaseModel):
    action: str = "allow"
    protocol: str = "tcp"
    port: str = ""
    source: str = ""
    comment: str = ""
    model_config = {"extra": "forbid"}


class BanCreate(BaseModel):
    ip: str
    model_config = {"extra": "forbid"}


class DockerPortsBody(BaseModel):
    ports: list[int] = Field(min_length=1)
    model_config = {"extra": "forbid"}


class AutobanLoginSource(BaseModel):
    enabled: bool = True
    threshold: int = Field(5, ge=1, le=1000)
    window_minutes: int = Field(10, ge=1, le=1440)
    ban_minutes: int = Field(60, ge=5, le=43200)
    model_config = {"extra": "forbid"}


class AutobanBlockSource(AutobanLoginSource):
    min_ports: int = Field(5, ge=1, le=100)


class AutobanConfigBody(BaseModel):
    enabled: bool = False
    dry_run: bool = True
    escalate: bool = True
    failed_logins: AutobanLoginSource = Field(default_factory=AutobanLoginSource)  # type: ignore[arg-type]
    ufw_blocks: AutobanBlockSource = Field(default_factory=AutobanBlockSource)  # type: ignore[arg-type]
    allowlist: list[str] = Field(default_factory=list)
    max_active_bans: int = Field(200, ge=1, le=2000)
    max_bans_per_sweep: int = Field(10, ge=1, le=100)
    max_bans_per_day: int = Field(200, ge=1, le=5000)
    model_config = {"extra": "forbid"}


class AutobanRunBody(BaseModel):
    apply: bool = False
    model_config = {"extra": "forbid"}


def _error_detail(e: Exception) -> str:
    detail = str(e)
    low = detail.lower()
    if ("password is required" in low or "interactive authentication" in low) and SUDO_HINT not in detail:
        detail = f"{detail} {SUDO_HINT}"
    return detail


def _raise_http(e: Exception) -> None:
    if isinstance(e, HTTPException):
        raise e
    detail = _error_detail(e)
    logger.error("access_control: %s", detail, exc_info=not isinstance(e, RuntimeError))
    if isinstance(e, RuntimeError):
        raise HTTPException(status_code=400, detail=detail)
    raise HTTPException(status_code=500, detail=detail)


def _notify(kind: str, title: str, message: str = "") -> None:
    """Publish a durable Notification Center event (must never break the request)."""
    try:
        from backend.services.notifications_service import emit_event

        emit_event(kind, title, message, source="firewall")
    except Exception:  # noqa: BLE001 — notifications are best-effort
        logger.warning("firewall: could not emit notification %r", title, exc_info=True)


@router.get("/status")
async def security_status() -> dict:  # type: ignore[return-value]
    def _load() -> dict:
        status: dict = {"ufw": None, "failed_logins_24h": 0, "blocked_packets_24h": 0, "bans_count": 0}
        ufw_state: dict | None = None
        try:
            ufw_state = ufw_status()
            status["ufw"] = {
                "installed": ufw_installed(),
                "enabled": ufw_state["enabled"],
                "logging": ufw_state["logging"],
                "defaults": ufw_state["defaults"],
                "rules_count": len(ufw_state["rules"]),
            }
        except Exception as e:
            logger.error("security status ufw: %s", e)
            status["ufw"] = {"installed": ufw_installed(), "error": _error_detail(e)}
        try:
            status["failed_logins_24h"] = get_failed_logins(hours=24, limit=0)["total_events"]
        except Exception as e:
            logger.error("security status failed_logins: %s", e)
        try:
            # Reuse the rules already fetched above; parses the (cached) kernel log.
            if ufw_state is not None:
                status["bans_count"] = len(list_bans(ufw_state["rules"]))
            status["blocked_packets_24h"] = get_firewall_blocks(hours=24, limit=0, ufw_state=ufw_state)["total_events"]
        except Exception as e:
            logger.error("security status firewall log: %s", e)
        try:
            status["autoban"] = autoban_service.summary()
        except Exception as e:
            logger.error("security status auto-ban: %s", e)
            status["autoban"] = {
                "enabled": False,
                "dry_run": True,
                "active_bans": 0,
                "banned_today": 0,
                "last_run_at": None,
            }
        return status

    try:
        return await asyncio.to_thread(_load)
    except Exception as e:  # pragma: no cover — defensive
        _raise_http(e)


@router.get("/ufw/rules")
async def list_ufw_rules() -> dict:  # type: ignore[return-value]
    try:
        return await asyncio.to_thread(ufw_status)
    except Exception as e:
        _raise_http(e)


@router.post("/ufw/rules")
async def add_ufw_rule(body: UfwRuleCreate) -> dict:
    try:
        num = await asyncio.to_thread(
            ufw_add_rule,
            action=body.action,
            protocol=body.protocol,
            port=body.port,
            source=body.source,
            comment=body.comment,
        )
    except Exception as e:
        _raise_http(e)
    target = f"{body.port or 'any port'}/{body.protocol}" if body.protocol != "any" else (body.port or "any port")
    logger.info(
        "firewall: rule %s added (%s %s from %s) as #%s",
        body.action,
        target,
        body.protocol,
        body.source or "anywhere",
        num,
    )
    _notify(
        "info",
        "Firewall rule added",
        f"{body.action} {target} from {body.source or 'anywhere'}" + (f" ({body.comment})" if body.comment else ""),
    )
    return {"status": "added", "num": num, "rule": body.model_dump()}


@router.get("/docker-ports")
async def get_docker_ports() -> dict:
    """TCP ports the host's Docker bridge subnets may reach (issue #28)."""
    try:
        ports = await asyncio.to_thread(docker_allow_ports)
    except Exception as e:
        _raise_http(e)
    return {"ports": ports, "default": DEFAULT_DOCKER_PORTS, "max": MAX_DOCKER_PORTS}


@router.put("/docker-ports")
async def set_docker_ports(body: DockerPortsBody) -> dict:
    """Replace the Docker allow-port list and reconcile the `ethos-docker` rules."""
    try:
        ports = await asyncio.to_thread(set_docker_allow_ports, body.ports)
        # min_interval=0 bypasses the 300 s throttle but keeps the
        # ufw-installed + enabled guards, so a disabled firewall is never touched.
        reconciled = await asyncio.to_thread(maybe_ensure_docker_rules, 0)
    except Exception as e:
        _raise_http(e)
    logger.info("firewall: docker allow ports updated to %s (reconciled %s)", ports, reconciled)
    _notify(
        "info", "Docker subnet ports updated", f"Containers may reach host ports: {', '.join(str(p) for p in ports)}"
    )
    return {"status": "updated", "ports": ports, "reconciled": reconciled}


@router.delete("/ufw/rules/{num}")
async def delete_ufw_rule(num: int) -> dict:
    try:
        await asyncio.to_thread(ufw_delete_rule, num)
    except Exception as e:
        _raise_http(e)
    logger.info("firewall: rule #%s deleted", num)
    _notify("info", "Firewall rule deleted", f"Rule #{num} removed")
    return {"status": "deleted", "num": num}


@router.post("/ufw/enable")
async def enable_ufw() -> dict:
    try:
        await asyncio.to_thread(ufw_set_enabled, True)
    except Exception as e:
        _raise_http(e)
    logger.info("firewall: UFW enabled")
    _notify("success", "Firewall enabled", "Incoming connections are now filtered by UFW.")
    return {"status": "enabled"}


@router.post("/ufw/disable")
async def disable_ufw() -> dict:
    try:
        await asyncio.to_thread(ufw_set_enabled, False)
    except Exception as e:
        _raise_http(e)
    logger.warning("firewall: UFW disabled")
    _notify("warning", "Firewall disabled", "Incoming connections are no longer filtered.")
    return {"status": "disabled"}


@router.get("/failed-logins")
async def failed_logins(
    hours: int = Query(24, ge=1, le=24 * 30),
    limit: int = Query(50, ge=0, le=500),
) -> dict:  # type: ignore[return-value]
    try:
        return await asyncio.to_thread(get_failed_logins, hours=hours, limit=limit)
    except Exception as e:
        _raise_http(e)


@router.get("/firewall-log")
async def firewall_log(
    hours: int = Query(24, ge=1, le=24 * 30),
    limit: int = Query(50, ge=0, le=500),
    external: bool = False,
) -> dict:  # type: ignore[return-value]
    try:
        return await asyncio.to_thread(get_firewall_blocks, hours=hours, limit=limit, external_only=external)
    except Exception as e:
        _raise_http(e)


@router.get("/firewall-log/export")
async def export_firewall_log(
    hours: int = Query(24, ge=1, le=24 * 30),
    external: bool = False,
) -> Response:
    try:
        data = await asyncio.to_thread(get_firewall_blocks, hours=hours, limit=10000, external_only=external)
    except Exception as e:
        _raise_http(e)
    lines = ["timestamp,ip,proto,dport,sport,service,iface,dst"]
    for ev in data.get("events", []):
        ts = ev.get("ts", "")
        ip = ev.get("ip", "")
        proto = ev.get("proto", "")
        dport = ev.get("dport", "")
        sport = ev.get("sport", "")
        service = ev.get("service", "")
        iface = ev.get("iface", "")
        dst = ev.get("dst", "")
        # Escape commas
        def esc(v): return '"' + str(v).replace('"', '""') + '"' if ',' in str(v) else str(v)
        lines.append(f"{esc(ts)},{esc(ip)},{esc(proto)},{esc(dport)},{esc(sport)},{esc(service)},{esc(iface)},{esc(dst)}")
    csv_content = "\n".join(lines)
    return Response(
        content=csv_content,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=intrusions_{hours}h.csv"},
    )


@router.get("/firewall-log/stats")
async def firewall_log_stats(
    hours: int = Query(24, ge=1, le=24 * 30),
    external: bool = False,
) -> dict:
    try:
        data = await asyncio.to_thread(get_firewall_blocks, hours=hours, limit=0, external_only=external)
    except Exception as e:
        _raise_http(e)
    # Aggregate per service and top attackers
    from collections import Counter
    service_counter = Counter()
    ip_counter = Counter()
    for ev in data.get("events", []):
        svc = ev.get("service") or ev.get("dport") or "unknown"
        service_counter[svc] += 1
        ip_counter[ev.get("ip")] += 1
    # Top 10 services
    top_services = [{"service": s, "count": c} for s, c in service_counter.most_common(10)]
    top_attackers = [{"ip": ip, "count": c} for ip, c in ip_counter.most_common(10)]
    return {
        "total_events": data.get("total_events", 0),
        "by_service": top_services,
        "top_attackers": top_attackers,
        "by_ip": data.get("by_ip", []),
    }


class UfwLoggingBody(BaseModel):
    enabled: bool = True
    model_config = {"extra": "forbid"}


@router.post("/ufw/logging")
async def set_ufw_logging(body: UfwLoggingBody) -> dict:
    try:
        await asyncio.to_thread(ufw_set_logging, body.enabled)
    except Exception as e:
        _raise_http(e)
    logger.info("firewall: UFW packet logging %s", "enabled" if body.enabled else "disabled")
    _notify(
        "info",
        "Firewall logging " + ("enabled" if body.enabled else "disabled"),
        "Blocked packets are recorded" if body.enabled else "Blocked packets are not recorded",
    )
    return {"status": "logging", "enabled": body.enabled}


@router.post("/bans")
async def create_ban(body: BanCreate) -> dict:
    try:
        result = await asyncio.to_thread(ban_ip, body.ip)
    except Exception as e:
        _raise_http(e)
    if result.get("already_banned"):
        logger.info("firewall: ban for %s already present", body.ip)
    else:
        logger.warning("firewall: banned %s", body.ip)
        _notify("warning", "IP banned", f"{body.ip} is blocked by UFW.")
    return result


class BanBulkBody(BaseModel):
    ips: list[str] = Field(min_length=1, max_length=50)
    model_config = {"extra": "forbid"}


@router.post("/bans/bulk")
async def create_bans_bulk(body: BanBulkBody) -> dict:
    try:
        result = await asyncio.to_thread(ban_ips, body.ips)
    except Exception as e:
        _raise_http(e)
    banned = result.get("banned", 0)
    logger.warning(
        "firewall: bulk ban — %s banned, %s already, %s failed",
        banned,
        result.get("already", 0),
        len(result.get("errors") or []),
    )
    if banned:
        _notify("warning", "IPs banned", f"{banned} address(es) blocked by UFW.")
    return result


@router.get("/bans")
async def get_bans() -> dict:  # type: ignore[return-value]
    def _load() -> dict:
        bans = list_bans()
        try:
            enabled = ufw_status()["enabled"]
        except Exception as e:  # noqa: BLE001 — bans are still useful
            logger.warning("firewall: could not read UFW state for bans: %s", e)
            enabled = None
        return {"bans": bans, "total": len(bans), "ufw_enabled": enabled}

    try:
        return await asyncio.to_thread(_load)
    except Exception as e:
        _raise_http(e)


@router.delete("/bans/{ip:path}")
async def delete_ban(ip: str) -> dict:
    """Remove a ban. `{ip:path}` so CIDR bans (a.b.c.0/24) can be unbanned.

    Auto-bans also get a cooldown so the engine does not re-ban the same host
    while the admin is still looking at it.
    """
    try:
        result = await asyncio.to_thread(autoban_service.unban, ip)
    except Exception as e:
        _raise_http(e)
    removed = result.get("removed", 0)
    logger.warning("firewall: unban %s — %s rule(s) removed (auto=%s)", ip, removed, result.get("was_auto"))
    _notify("info", "IP unbanned", f"{ip} is no longer blocked ({removed} rule(s) removed).")
    return {"status": "unbanned", "ip": ip, "removed": removed, "was_auto": bool(result.get("was_auto"))}


# ── Auto-ban (temporary, escalating, allowlist-protected) ──


@router.get("/autoban")
async def get_autoban() -> dict:  # type: ignore[return-value]
    """Auto-ban config, active bans, history and protection rules."""
    try:
        return await asyncio.to_thread(autoban_service.status)
    except Exception as e:
        _raise_http(e)


@router.put("/autoban")
async def put_autoban(body: AutobanConfigBody) -> dict:
    try:
        config = await asyncio.to_thread(autoban_service.save_config, body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        _raise_http(e)
    logger.info("firewall: auto-ban config updated (enabled=%s, dry_run=%s)", config["enabled"], config["dry_run"])
    if not config["enabled"]:
        state = "Disabled"
    elif config["dry_run"]:
        state = "Enabled in dry-run mode (no rule is created)"
    else:
        state = "Enabled"
    _notify("info", "Auto-ban settings updated", state)
    return {"status": "saved", "config": config}


@router.post("/autoban/run")
async def run_autoban(body: AutobanRunBody | None = None) -> dict:
    """Run one detection pass. `apply=false` is a preview and never touches UFW."""
    apply = bool(body.apply) if body else False
    try:
        result = await asyncio.to_thread(autoban_service.run_sweep, apply=apply)
    except Exception as e:
        _raise_http(e)
    logger.info(
        "firewall: auto-ban run (apply=%s) — %s candidate(s), %s banned",
        apply,
        len(result.get("candidates") or []),
        len(result.get("banned") or []),
    )
    return result


@router.get("/autoban/history")
async def autoban_history(limit: int = Query(50, ge=1, le=200)) -> dict:
    try:
        data = await asyncio.to_thread(autoban_service.status)
    except Exception as e:
        _raise_http(e)
    return {"history": (data.get("history") or [])[:limit]}


# ── Secure SignIn guard (#453): persistent brute-force blocks + IP allowlist ──


class LoginGuardConfigBody(BaseModel):
    enabled: Optional[bool] = None
    max_attempts: Optional[int] = None
    window_seconds: Optional[int] = None
    allowlist: Optional[list[str]] = None
    model_config = {"extra": "forbid"}


@router.get("/login-guard")
async def get_login_guard() -> dict:  # type: ignore[return-value]
    """Guard config and the list of currently blocked addresses."""
    try:
        return await asyncio.to_thread(login_guard.status)
    except Exception as e:
        _raise_http(e)


@router.put("/login-guard")
async def put_login_guard(body: LoginGuardConfigBody) -> dict:
    try:
        config = await asyncio.to_thread(
            login_guard.update_config,
            enabled=body.enabled,
            max_attempts=body.max_attempts,
            window_seconds=body.window_seconds,
            allowlist=body.allowlist,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        _raise_http(e)
    logger.info("login-guard: config updated (enabled=%s, max_attempts=%s)", config["enabled"], config["max_attempts"])
    return {"status": "saved", "config": config}


@router.delete("/login-guard/blocks/{ip}")
async def delete_login_guard_block(ip: str) -> dict:
    """Manually lift a temporary sign-in block (Settings → Secure SignIn)."""
    try:
        removed = await asyncio.to_thread(login_guard.unblock, ip)
    except Exception as e:
        _raise_http(e)
    if not removed:
        raise HTTPException(status_code=404, detail="No active block for this address")
    logger.info("login-guard: manually unblocked %s", ip)
    return {"status": "unblocked", "ip": ip}


# ── Firewall schedules ──

class FirewallScheduleCreate(BaseModel):
    name: str
    enabled: bool = True
    type: str = "window"  # window | cron
    schedule: dict
    profile: str | None = None
    rules: list[dict] | None = None
    model_config = {"extra": "forbid"}

class FirewallScheduleUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    schedule: dict | None = None
    profile: str | None = None
    rules: list[dict] | None = None
    model_config = {"extra": "forbid"}

@router.get("/firewall/schedules")
async def list_firewall_schedules():
    schedules = await asyncio.to_thread(load_firewall_schedules)
    return {"schedules": schedules}

@router.post("/firewall/schedules")
async def create_firewall_schedule(body: FirewallScheduleCreate):
    import uuid
    schedules = await asyncio.to_thread(load_firewall_schedules)
    new_sched = {
        "id": str(uuid.uuid4()),
        "name": body.name,
        "enabled": body.enabled,
        "type": body.type,
        "schedule": body.schedule,
        "profile": body.profile,
        "rules": body.rules or [],
    }
    schedules.append(new_sched)
    await asyncio.to_thread(save_firewall_schedules, schedules)
    logger.info("firewall schedule created %s", new_sched["id"])
    return {"status": "created", "schedule": new_sched}

@router.put("/firewall/schedules/{sched_id}")
async def update_firewall_schedule(sched_id: str, body: FirewallScheduleUpdate):
    schedules = await asyncio.to_thread(load_firewall_schedules)
    for s in schedules:
        if s.get("id") == sched_id:
            if body.name is not None:
                s["name"] = body.name
            if body.enabled is not None:
                s["enabled"] = body.enabled
            if body.schedule is not None:
                s["schedule"] = body.schedule
            if body.profile is not None:
                s["profile"] = body.profile
            if body.rules is not None:
                s["rules"] = body.rules
            await asyncio.to_thread(save_firewall_schedules, schedules)
            logger.info("firewall schedule updated %s", sched_id)
            return {"status": "updated", "schedule": s}
    raise HTTPException(status_code=404, detail="Schedule not found")

@router.delete("/firewall/schedules/{sched_id}")
async def delete_firewall_schedule(sched_id: str):
    schedules = await asyncio.to_thread(load_firewall_schedules)
    new_schedules = [s for s in schedules if s.get("id") != sched_id]
    if len(new_schedules) == len(schedules):
        raise HTTPException(status_code=404, detail="Schedule not found")
    await asyncio.to_thread(save_firewall_schedules, new_schedules)
    logger.info("firewall schedule deleted %s", sched_id)
    return {"status": "deleted"}

@router.post("/firewall/schedules/apply")
async def apply_firewall_schedules():
    schedules = await asyncio.to_thread(load_firewall_schedules)
    results = []
    for s in schedules:
        res = await asyncio.to_thread(apply_firewall_schedule, s, False)
        results.append({"id": s["id"], **res})
    return {"applied": results}

@router.get("/firewall/preview")
async def preview_firewall():
    preview = await asyncio.to_thread(preview_effective_rules)
    return preview

@router.get("/firewall/profiles")
async def list_firewall_profiles():
    # static profiles
    from backend.services.access_control_service import _SERVICE_PROFILES
    return {"profiles": {k: v for k, v in _SERVICE_PROFILES.items()}}

@router.post("/firewall/schedules/{sched_id}/rollback")
async def rollback_firewall_schedule_endpoint(sched_id: str):
    res = await asyncio.to_thread(rollback_firewall_schedule, sched_id)
    logger.info("firewall schedule rollback %s removed %s rules", sched_id, res["removed"])
    return {"status": "rolled_back", "removed": res["removed"]}


# ── GeoIP ──

class GeoIPPolicyBody(BaseModel):
    blocked: dict[str, list[str]] = Field(default_factory=dict)
    model_config = {"extra": "forbid"}

class GeoIPEnableBody(BaseModel):
    enabled: bool
    model_config = {"extra": "forbid"}

@router.get("/geoip/status")
async def geoip_status() -> dict:  # type: ignore[return-value]
    try:
        return await asyncio.to_thread(geoip_service.status)
    except Exception as e:
        _raise_http(e)

@router.get("/geoip/metrics")
async def geoip_metrics(hours: int = 24) -> dict:  # type: ignore[return-value]
    try:
        return await asyncio.to_thread(geoip_service.get_metrics, hours=hours)
    except Exception as e:
        _raise_http(e)

@router.put("/geoip/policy")
async def geoip_policy(body: GeoIPPolicyBody) -> dict:
    try:
        cfg = await asyncio.to_thread(geoip_service.save_policy, body.blocked)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        _raise_http(e)
    logger.info("geoip: policy updated (%d ports)", len(cfg.get("blocked", {})))
    return {"status": "saved", "config": cfg}

@router.post("/geoip/enable")
async def geoip_enable(body: GeoIPEnableBody) -> dict:
    try:
        cfg = await asyncio.to_thread(geoip_service._load_config)
        cfg["enabled"] = body.enabled
        await asyncio.to_thread(geoip_service._save_config, cfg)
    except Exception as e:
        _raise_http(e)
    logger.info("geoip: enabled=%s", body.enabled)
    return {"status": "updated", "enabled": body.enabled}

@router.post("/geoip/update")
async def geoip_update() -> dict:
    try:
        result = await asyncio.to_thread(geoip_service.update_db)
    except Exception as e:
        _raise_http(e)
    logger.info("geoip: DB updated")
    return result
