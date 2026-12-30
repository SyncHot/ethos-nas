#!/usr/bin/env python3
"""Monthly RAID scrub cron entry point."""
from __future__ import annotations
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.services.raid_service import scrub_all_arrays

logger = logging.getLogger("ethos-nas.services.raid_scrub_cron")

def main():
    summary = scrub_all_arrays()
    logger.info("RAID scrub started for %d arrays", len(summary))
    for md, info in summary.items():
        logger.info("  %s: %s", md, info)

if __name__ == "__main__":
    main()