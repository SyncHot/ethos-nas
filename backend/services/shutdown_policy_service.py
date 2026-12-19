"""EthOS NAS — low-power auto-shutdown policy (#181, EPIC #145 surface 2).

A versioned json_store policy (enabled, battery/load thresholds, delay,
action) plus a background checker that consumes the read-only UPS status from
``ups_service`` (#179) and decides whether the server should gracefully shut
down on battery. A **dry-run** mode evaluates the exact same decision path and
logs/emits the intended action without powering anything off, so operators can
trust the policy before a real outage.

Hard rules honoured here:
  * store via ``json_store`` (versioned, migrate callable) — never json.dump;
  * real power actions reuse the existing root path only:
    ``sudo -n systemctl shutdown|reboot`` with an argument list (the sudoers
    rules in ``setup_scripts/setup_service.sh`` already allow exactly these
    two commands — no new sudoers rule, no second shutdown mechanism);
  * notifications via ``emit_event``; child logger
    ``ethos-nas.services.shutdown_policy``; every failure path logs;
  * the checker never raises out of a tick — one bad probe must not kill it.

Decision semantics (recorded on #181):
  * thresholds only trigger while the UPS is discharging (``OB``/``DISCHRG``)
    — charging at low charge is not a power failure;
  * trigger = battery ≤ battery threshold OR (load threshold set AND
    load ≥ load threshold);
  * ``delay_seconds`` is a grace period: the condition must persist that long
    before the action fires (tracked in memory, reset when it clears).

Safe defaults: ``enabled=false`` and ``dry_run=true`` — an operator opts into
a real power-off deliberately.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from datetime import datetime, timezone
from typing import Optional

from backend.config import settings
from backend.services import json_store, ups_service
from backend.services.notifications_service import emit_event

logger = logging.getLogger("ethos-nas.services.shutdown_policy_service")

DATA_FILE = settings.DATA_DIR / "shutdown_policy.json"
SCHEMA_VERSION = 1

CHECK_INTERVAL_SECONDS = 60.0
ACTIONS = ("shutdown", "reboot")

# In-memory breach tracking (deliberately not persisted: after a restart the
# grace period starts over, which is the safe direction — it delays, never
# accelerates, a power-off).
_breach_since: Optional[float] = None
_acted_for_episode = False
_task: Optional[asyncio.Task] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_policy() -> dict:
    return {
        "enabled": False,
        "dry_run": True,
        "battery_threshold_percent": 20,
        "load_threshold_percent": None,
        "delay_seconds": 300,
        "action": "shutdown",
    }


def _default_store() -> dict:
    return {"version": SCHEMA_VERSION, "policy": _default_policy(), "last_evaluation": None, "last_action_at": None}


def _migrate(from_version: int, to_version: int, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("shutdown policy store is not an object")
    policy = data.get("policy")
    if not isinstance(policy, dict):
        policy = {}
    merged = _default_policy()
    merged.update({k: v for k, v in policy.items() if k in merged})
    data["policy"] = merged
    return data


_STORE = json_store.get(DATA_FILE, _default_store, version=SCHEMA_VERSION, migrate=_migrate)


# ── Validation / normalisation ───────────────────────────────────────────────


def _percent(raw, field: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be an integer between 0 and 100") from None
    if not 0 <= value <= 100:
        raise ValueError(f"{field} must be between 0 and 100")
    return value


def normalize_policy(raw: dict) -> dict:
    """Validate + normalise a policy payload. Raises ``ValueError`` on bad input."""
    if not isinstance(raw, dict):
        raise ValueError("Policy payload must be an object")
    policy = _default_policy()

    policy["enabled"] = bool(raw.get("enabled", policy["enabled"]))
    policy["dry_run"] = bool(raw.get("dry_run", policy["dry_run"]))

    if raw.get("battery_threshold_percent") is not None:
        policy["battery_threshold_percent"] = _percent(raw["battery_threshold_percent"], "Battery threshold")

    load_raw = raw.get("load_threshold_percent")
    policy["load_threshold_percent"] = None if load_raw is None else _percent(load_raw, "Load threshold")

    delay_raw = raw.get("delay_seconds", policy["delay_seconds"])
    try:
        delay = int(delay_raw)
    except (TypeError, ValueError):
        raise ValueError("Delay must be an integer number of seconds between 0 and 3600") from None
    if not 0 <= delay <= 3600:
        raise ValueError("Delay must be between 0 and 3600 seconds")
    policy["delay_seconds"] = delay

    action = str(raw.get("action") or policy["action"]).strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"Action must be one of: {', '.join(ACTIONS)}")
    policy["action"] = action
    return policy


# ── Store access ─────────────────────────────────────────────────────────────


def get_policy() -> dict:
    """Full store view: policy + last evaluation + last action timestamp."""
    data = _STORE.load()
    return {
        "policy": dict(data.get("policy") or _default_policy()),
        "last_evaluation": data.get("last_evaluation"),
        "last_action_at": data.get("last_action_at"),
    }


def update_policy(payload: dict) -> dict:
    """Validate and persist a new policy. Resets the in-memory breach state."""
    global _breach_since, _acted_for_episode
    policy = normalize_policy(payload)

    def _mutate(store: dict) -> dict:
        store["policy"] = policy
        return store

    _STORE.update(_mutate)
    _breach_since = None
    _acted_for_episode = False
    logger.info(
        "Shutdown policy updated: enabled=%s dry_run=%s battery<=%s%% load>=%s delay=%ss action=%s",
        policy["enabled"],
        policy["dry_run"],
        policy["battery_threshold_percent"],
        policy["load_threshold_percent"],
        policy["delay_seconds"],
        policy["action"],
    )
    return get_policy()


# ── Evaluation (pure — no side effects, used by checker and test endpoint) ───


def _is_discharging(ups: dict) -> bool:
    tokens = [t for t in str(ups.get("status") or "").split() if t]
    return "OB" in tokens or "DISCHRG" in tokens


def evaluate(policy: dict, ups: dict) -> dict:
    """Decide what the policy would do given a UPS state. Never raises.

    Returns ``{"triggered", "reasons", "action", "ups_available", "synthetic"}``
    — ``synthetic`` marks states fed by the test endpoint (never executed).
    """
    result = {
        "triggered": False,
        "reasons": [],
        "action": None,
        "ups_available": bool(ups.get("available")),
        "synthetic": bool(ups.get("synthetic")),
        "evaluated_at": _now_iso(),
    }
    if not ups.get("available"):
        result["reasons"].append(f"UPS unavailable ({ups.get('reason') or 'unknown'}) — no decision possible")
        return result

    battery = ups.get("battery_percent")
    load = ups.get("load_percent")
    discharging = _is_discharging(ups)

    if not discharging:
        result["reasons"].append("UPS on line power — thresholds do not trigger while charging")
        return result

    battery_threshold = policy.get("battery_threshold_percent")
    if isinstance(battery, (int, float)) and isinstance(battery_threshold, (int, float)):
        if battery <= battery_threshold:
            result["triggered"] = True
            result["reasons"].append(f"battery {battery:g}% ≤ threshold {battery_threshold}% while discharging")

    load_threshold = policy.get("load_threshold_percent")
    if isinstance(load, (int, float)) and isinstance(load_threshold, (int, float)):
        if load >= load_threshold:
            result["triggered"] = True
            result["reasons"].append(f"load {load:g}% ≥ threshold {load_threshold}% while discharging")

    if result["triggered"]:
        result["action"] = policy.get("action") or "shutdown"
    else:
        result["reasons"].append("thresholds not breached")
    return result


def evaluate_state(policy: dict, ups: dict) -> dict:
    """Evaluate + record the evaluation in the store (for the test endpoint)."""
    evaluation = evaluate(policy, ups)
    _STORE.update(lambda store: {**store, "last_evaluation": evaluation})
    return evaluation


# ── Real power action (reuses the existing sudoers root path) ────────────────


def _execute_action(action: str) -> tuple[bool, str]:
    """``sudo -n systemctl <action>`` — argument list only, never a shell.

    Returns ``(ok, detail)``; never raises. This is the exact command the
    admin ``POST /api/system/shutdown`` endpoint runs, covered by the existing
    sudoers rules (no new rule, no second mechanism).
    """
    if action not in ACTIONS:
        return False, f"Refusing unknown action: {action!r}"
    try:
        run = subprocess.run(  # noqa: S603 — argument list only, sudoers-pinned commands
            ["sudo", "-n", "systemctl", action],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Shutdown policy could not run systemctl %s: %s", action, exc, exc_info=True)
        return False, str(exc)
    if run.returncode != 0:
        detail = (run.stderr or run.stdout or "").strip()[:200]
        logger.error("systemctl %s exited %s — %s", action, run.returncode, detail)
        return False, f"systemctl {action} exited {run.returncode}: {detail}"
    return True, f"systemctl {action} accepted"


# ── Background checker ───────────────────────────────────────────────────────


async def _tick() -> None:
    global _breach_since, _acted_for_episode

    view = get_policy()
    policy = view["policy"]
    if not policy.get("enabled"):
        _breach_since = None
        _acted_for_episode = False
        return

    try:
        ups = await asyncio.to_thread(ups_service.probe)
    except Exception:  # noqa: BLE001 — a broken probe must not kill the loop
        logger.error("Shutdown policy UPS probe failed", exc_info=True)
        return

    evaluation = evaluate(policy, ups)
    _STORE.update(lambda store: {**store, "last_evaluation": evaluation})

    if not evaluation["triggered"]:
        if _breach_since is not None:
            logger.info("Shutdown policy condition cleared — grace period reset")
        _breach_since = None
        _acted_for_episode = False
        return

    now = time.monotonic()
    if _breach_since is None:
        _breach_since = now
        logger.warning("Shutdown policy condition breached: %s", "; ".join(evaluation["reasons"]))
        return

    elapsed = now - _breach_since
    delay = int(policy.get("delay_seconds") or 0)
    if elapsed < delay or _acted_for_episode:
        return

    action = evaluation.get("action") or "shutdown"
    if policy.get("dry_run"):
        _acted_for_episode = True
        logger.warning(
            "Shutdown policy DRY-RUN: would %s now (breached %.0fs ago) — %s",
            action,
            elapsed,
            "; ".join(evaluation["reasons"]),
        )
        emit_event(
            "warning",
            "Auto-shutdown policy (dry-run)",
            f"Would {action} the server: {'; '.join(evaluation['reasons'])}. "
            "Dry-run is enabled — no power-off was executed.",
            source="shutdown-policy",
            dedupe_key="shutdown-policy-dry-run",
        )
        return

    _acted_for_episode = True
    ok, detail = await asyncio.to_thread(_execute_action, action)
    if ok:
        _STORE.update(lambda store: {**store, "last_action_at": _now_iso()})
        logger.warning("Shutdown policy executed %s — %s", action, detail)
        emit_event(
            "warning",
            f"Auto-shutdown: server is {action}ing now",
            f"Policy triggered after the grace period: {'; '.join(evaluation['reasons'])}.",
            source="shutdown-policy",
            dedupe_key="shutdown-policy-executed",
        )
    else:
        logger.error("Shutdown policy failed to %s: %s", action, detail)
        emit_event(
            "error",
            "Auto-shutdown policy failed",
            f"Could not {action} the server: {detail}",
            source="shutdown-policy",
            dedupe_key="shutdown-policy-failed",
        )


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad tick must not kill the loop
            logger.error("Shutdown policy check failed: %s", exc, exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


def start_checker() -> None:
    """Start the checker (idempotent). Called from app lifespan."""
    global _task
    if _task is not None and not _task.done():
        return
    logger.info("Shutdown policy checker starting (interval=%.0fs)", CHECK_INTERVAL_SECONDS)
    _task = asyncio.create_task(_loop())


async def stop_checker() -> None:
    """Stop the checker. Called from app lifespan shutdown."""
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _task = None


def reset_breach_state() -> None:
    """Test hook: clear the in-memory grace-period state."""
    global _breach_since, _acted_for_episode
    _breach_since = None
    _acted_for_episode = False
