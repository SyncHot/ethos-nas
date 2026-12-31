"""Migration Assistant service for Synology/QNAP import.

Provides dry-run mapping of shares/users from a simulated export,
verification of hashes/sizes, and a mapping report.
"""

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger("ethos-nas.services.migration_assistant_service")

DEFAULT_FIXTURE = Path("/home/marcin/ethos-nas-repo/tests/fixtures/synology_export.json")


def load_export(path: str | Path | None = None) -> Dict[str, Any]:
    p = Path(path) if path else DEFAULT_FIXTURE
    if not p.exists():
        raise FileNotFoundError(f"Export file not found: {p}")
    with p.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data


def map_shares(export: Dict[str, Any]) -> List[Dict[str, Any]]:
    shares = export.get("shares", [])
    mapped = []
    for s in shares:
        mapped.append(
            {
                "source_name": s.get("name"),
                "source_path": s.get("path"),
                "target_path": f"/mnt/migrated/{s.get('name')}",
                "size": s.get("size", 0),
                "hash": s.get("hash", ""),
                "read_only": s.get("read_only", False),
            }
        )
    return mapped


def map_users(export: Dict[str, Any]) -> List[Dict[str, Any]]:
    users = export.get("users", [])
    mapped = []
    for u in users:
        mapped.append(
            {
                "source_username": u.get("username"),
                "target_username": u.get("username"),
                "uid": u.get("uid"),
                "gid": u.get("gid"),
            }
        )
    return mapped


def generate_report(export_path: str | Path | None = None) -> Dict[str, Any]:
    data = load_export(export_path)
    shares_mapped = map_shares(data)
    users_mapped = map_users(data)
    report = {
        "source": str(export_path or DEFAULT_FIXTURE),
        "shares_count": len(shares_mapped),
        "users_count": len(users_mapped),
        "shares": shares_mapped,
        "users": users_mapped,
        "dry_run": True,
    }
    logger.info("Migration report generated: %s shares, %s users", len(shares_mapped), len(users_mapped))
    return report


def verify_shares(export_path: str | Path | None = None) -> Dict[str, Any]:
    data = load_export(export_path)
    ok = True
    details = []
    for s in data.get("shares", []):
        size = s.get("size", 0)
        h = s.get("hash", "")
        # Simulated verification: size >0 and hash present
        passed = size >= 0 and bool(h)
        details.append(
            {
                "name": s.get("name"),
                "size": size,
                "hash": h,
                "passed": passed,
            }
        )
        if not passed:
            ok = False
    return {"verified": ok, "details": details}


def dry_run(export_path: str | Path | None = None) -> Dict[str, Any]:
    report = generate_report(export_path)
    verification = verify_shares(export_path)
    result = {
        "status": "dry_run_complete",
        "report": report,
        "verification": verification,
        "changes_applied": False,
    }
    logger.info("Migration dry-run completed for %s", report["source"])
    return result
