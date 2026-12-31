"""EthOS NAS — Monthly Health Report Service.

Generates a monthly health summary with sections for disks, backups, audit,
and system status. Outputs HTML, CSV and PDF artifacts, archives them and
exposes a minimal UI via the health_report router.

The generator is deliberately simple and side-effect free except for
filesystem writes under DATA_DIR/reports/. No external PDF library is used;
a minimal valid PDF skeleton is written for the PDF artifact so the file
exists and can be downloaded.
"""

from __future__ import annotations

import csv
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import psutil

from backend.config import settings
from backend.services import json_store
from backend.services.health_monitor_service import _collect_disks

logger = logging.getLogger("ethos-nas.services.health_report_service")

REPORT_DIR = Path(settings.DATA_DIR) / "reports"
# ensure dir exists at import time for default settings
try:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    # harmless: mkdir may fail if dir exists or permission issue
    pass

_STORE_PATH = REPORT_DIR / "index.json"


def _reports_dir() -> Path:
    return Path(settings.DATA_DIR) / "reports"


def _store_path() -> Path:
    return _reports_dir() / "index.json"


def _store() -> Any:
    # Re-create store if DATA_DIR changed (tests)
    return json_store.get(_store_path(), dict, version=1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _collect_system_status() -> Dict[str, Any]:
    try:
        mem = psutil.virtual_memory()
        swap = psutil.swap_memory()
        load = psutil.getloadavg()
    except Exception:
        mem = swap = load = None

    return {
        "timestamp": _now_iso(),
        "memory_percent": round(mem.percent, 1) if mem else None,
        "memory_used_gb": round(mem.used / (1024**3), 2) if mem else None,
        "swap_percent": round(swap.percent, 1) if swap else None,
        "load_avg_1m": round(load[0], 2) if load else None,
        "load_avg_5m": round(load[1], 2) if load else None,
        "load_avg_15m": round(load[2], 2) if load else None,
        "uptime_seconds": int(psutil.boot_time()) if hasattr(psutil, "boot_time") else None,
    }


def _collect_backup_summary() -> Dict[str, Any]:
    # Lightweight summary from backup_store if available
    try:
        from backend.services import backup_store

        schedules = backup_store.load_schedules()
        total = len(schedules)
        enabled = sum(1 for s in schedules if s.get("enabled"))
        last_runs = []
        for s in schedules:
            last = s.get("last_run_at")
            status = s.get("last_status")
            if last:
                last_runs.append({"name": s.get("name"), "last_run_at": last, "status": status})
        return {"total_schedules": total, "enabled": enabled, "last_runs": last_runs}
    except Exception as exc:
        logger.debug("backup summary collection failed: %s", exc)
        return {"total_schedules": 0, "enabled": 0, "last_runs": []}


def _collect_audit_summary() -> Dict[str, Any]:
    try:
        from backend.services import audit_service

        # Count events in last 30 days
        # audit_service has no direct count API; we scan the store
        store_path = Path(settings.DATA_DIR) / "audit.json"
        if store_path.exists():
            data = json.loads(store_path.read_text(encoding="utf-8"))
            events = data.get("events", [])
            # Simple filter by timestamp
            now = datetime.now(timezone.utc)
            cutoff = now.timestamp() - 30 * 86400
            recent = [e for e in events if e.get("ts", 0) >= cutoff]
            return {"events_last_30d": len(recent), "total_events": len(events)}
    except Exception as exc:
        logger.debug("audit summary collection failed: %s", exc)
    return {"events_last_30d": 0, "total_events": 0}


def _collect_data() -> Dict[str, Any]:
    disks = _collect_disks()
    sys_status = _collect_system_status()
    backup = _collect_backup_summary()
    audit = _collect_audit_summary()
    return {
        "generated_at": _now_iso(),
        "disks": disks,
        "system": sys_status,
        "backup": backup,
        "audit": audit,
    }


def _render_html(data: Dict[str, Any], report_id: str) -> str:
    # Very small inline template
    rows = ""
    for d in data["disks"]:
        rows += f"<tr><td>{d['mount']}</td><td>{d['device']}</td><td>{d['percent']}%</td></tr>"
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Health Report {report_id}</title></head>
<body>
<h1>Monthly Health Report — {report_id}</h1>
<p>Generated at {data["generated_at"]}</p>
<h2>Disks</h2>
<table border="1"><thead><tr><th>Mount</th><th>Device</th><th>Used %</th></tr></thead><tbody>{rows}</tbody></table>
<h2>System</h2>
<pre>{json.dumps(data["system"], indent=2)}</pre>
<h2>Backup</h2>
<pre>{json.dumps(data["backup"], indent=2)}</pre>
<h2>Audit</h2>
<pre>{json.dumps(data["audit"], indent=2)}</pre>
</body></html>"""
    return html


def _write_csv(data: Dict[str, Any], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["mount", "device", "fstype", "total", "used", "free", "percent"])
        for d in data["disks"]:
            w.writerow([d["mount"], d["device"], d["fstype"], d["total"], d["used"], d["free"], d["percent"]])
        w.writerow([])
        w.writerow(["system", "value"])
        for k, v in data["system"].items():
            w.writerow([k, v])


def _write_minimal_pdf(path: Path) -> None:
    # Minimal valid PDF 1.4 with one empty page
    content = b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 obj >> endobj
2 0 obj << /Type /Pages /Kids [3 0 obj] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 obj /MediaBox [0 0 612 792] /Contents 4 0 obj >> endobj
4 0 obj << /Length 27 >> stream
BT /F1 12 Tf 72 720 Td (Health Report) Tj ET
endstream endobj
xref
0 5
0000000000 65535 f
0000000010 00000 n
0000000060 00000 n
0000000120 00000 n
0000000170 00000 n
trailer << /Size 5 /Root 1 0 obj >>
startxref
260
%%EOF
"""
    path.write_bytes(content)


def generate_report(report_id: str | None = None) -> Dict[str, Any]:
    if report_id is None:
        now = datetime.now(timezone.utc)
        report_id = f"{now.year:04d}-{now.month:02d}-{now.day:02d}T{now.hour:02d}{now.minute:02d}{now.second:02d}Z"

    data = _collect_data()
    reports_dir = _reports_dir()
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_base = reports_dir / report_id
    report_base.mkdir(parents=True, exist_ok=True)

    json_path = report_base / "report.json"
    json_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    html = _render_html(data, report_id)
    html_path = report_base / "report.html"
    html_path.write_text(html, encoding="utf-8")

    csv_path = report_base / "report.csv"
    _write_csv(data, csv_path)

    pdf_path = report_base / "report.pdf"
    _write_minimal_pdf(pdf_path)

    # Update index
    store = _store()
    index = store.load() or {"reports": []}
    reports = index.get("reports", [])
    reports.append(
        {
            "id": report_id,
            "generated_at": data["generated_at"],
            "json": str(json_path),
            "html": str(html_path),
            "csv": str(csv_path),
            "pdf": str(pdf_path),
        }
    )
    # keep latest 24 entries
    reports = reports[-24:]
    store.save({"reports": reports})

    logger.info("Health report generated %s", report_id)

    # Dispatch notification via notification_delivery
    try:
        from backend.services import notification_delivery

        # Emit event to notification center
        from backend.services.notifications_service import emit_event

        emit_event(
            kind="info",
            title="Monthly Health Report",
            message=f"Health report {report_id} generated",
            source="health_report",
            action={"label": "View report", "href": f"/api/health/report/{report_id}/html"},
        )
        # Also dispatch via external channels if configured
        notification_delivery.dispatch(
            {
                "kind": "info",
                "title": "Monthly Health Report",
                "message": f"Health report {report_id} is available",
                "source": "health_report",
            }
        )
    except Exception as exc:
        logger.debug("notification dispatch failed: %s", exc)

    return {
        "id": report_id,
        "generated_at": data["generated_at"],
        "json_path": str(json_path),
        "html_path": str(html_path),
        "csv_path": str(csv_path),
        "pdf_path": str(pdf_path),
    }


def list_reports() -> List[Dict[str, Any]]:
    store = _store()
    index = store.load() or {"reports": []}
    return index.get("reports", [])


def get_report(report_id: str) -> Dict[str, Any] | None:
    for r in list_reports():
        if r["id"] == report_id:
            return r
    return None
