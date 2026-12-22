#!/usr/bin/env python3
"""EthOS NAS — logging wrapper executed by managed crontab lines (#334).

Cron hands each line to a shell with a minimal environment, so a managed job
is scheduled as::

    <schedule> ETHOS_DATA_DIR=<dir> <python> <repo>/backend/services/cron_runner.py <job_id>

The absolute script path and the inline ``ETHOS_DATA_DIR`` are deliberate:
cron does not inherit the systemd unit's environment, and the wrapper must
write its run record into the same data dir the service uses.

The wrapper resolves the job's real command from the cron_runs store (the
crontab line only carries the job id), executes it through
:func:`backend.services.cron_runs.run_job`, appends the run record and exits
with the command's exit code so cron sees the real result. Jobs whose command
was never recorded (legacy unwrapped entries, lost store) log an error and
exit 1 without touching anything else.

Run manually for tests/diagnostics::

    ETHOS_DATA_DIR=/tmp/data .venv/bin/python backend/services/cron_runner.py <job_id>
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

# Make `backend` importable when invoked by absolute script path from cron
# (no PYTHONPATH, arbitrary cwd). Harmless under `python -m`.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("ethos-nas.services.cron_runner")


def main(argv: list[str]) -> int:
    # Standalone CLI: cron captures stderr, so log there explicitly (the
    # service's logging setup lives in the web process, not here).
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="ethos-nas cron_runner: %(levelname)s %(message)s",
    )
    if len(argv) != 2:
        logger.error("usage: %s <job_id>", Path(argv[0]).name)
        return 2

    job_id = argv[1]
    # Imported lazily so the sys.path fix above applies first.
    from backend.services import cron_runs

    command = cron_runs.get_command(job_id)
    if not command:
        logger.error(
            "no command recorded for job %s — was it created through the EthOS cron API?",
            job_id,
        )
        return 1

    record = cron_runs.run_job(job_id, command, trigger="schedule")
    exit_code = record.get("exit_code")
    if exit_code is None:
        return 1
    return int(exit_code)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
