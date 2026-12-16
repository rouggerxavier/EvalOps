"""Worker cron: daily maintenance cleanup (expired rows and traces past their project's retention)."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.maintenance.cleanup import _totals, cleanup_expired_traces, run_expired_rows

logger = logging.getLogger("evalops.worker.maintenance")

DEFAULT_MAINTENANCE_HOUR = 3
CLEANUP_BATCH_SIZE = 1000
REPORT_AFTER_SECONDS = 240  # below arq's default job_timeout


def maintenance_timezone() -> tzinfo:
    """Timezone of the cron schedule; EVALOPS_MAINTENANCE_TZ (IANA name) overrides, UTC by default."""
    # timezone.utc needs no tz database, which slim images may lack.
    raw = os.environ.get("EVALOPS_MAINTENANCE_TZ", "").strip()
    if not raw or raw.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("maintenance.bad_timezone", extra={"event": "maintenance.bad_timezone"})
        return timezone.utc


def maintenance_hour() -> int:
    """Hour (0-23, in maintenance_timezone) for the daily cleanup; EVALOPS_MAINTENANCE_HOUR overrides."""
    raw = os.environ.get("EVALOPS_MAINTENANCE_HOUR", "").strip()
    try:
        hour = int(raw)
    except ValueError:
        return DEFAULT_MAINTENANCE_HOUR
    return hour if 0 <= hour <= 23 else DEFAULT_MAINTENANCE_HOUR


def _cleanup(db_factory) -> dict:
    # Bounded batches, each committed by the cleanup services, so a backlog never runs into job_timeout as one pass.
    now = datetime.now(timezone.utc)
    summaries = []
    with db_factory() as db:
        while True:
            batch = run_expired_rows(db, now=now, dry_run=False, limit=CLEANUP_BATCH_SIZE)
            summaries.extend(batch)
            # Stop on a batch that deleted nothing: non-expired or unsafe rows stay and would loop forever.
            if not any(s.deleted_rows for s in batch):
                break
        # Pages through its own windows and commits per trace: skipped traces do not end this pass.
        summaries.append(cleanup_expired_traces(db, now=now, dry_run=False))
    totals = _totals(summaries)
    logger.info("maintenance.cron_done", extra={"event": "maintenance.cron_done", **totals})
    return totals


async def maintenance_cleanup_job(ctx: dict) -> dict:
    """A first trace purge can outlast job_timeout: free the job slot and let the thread finish and log on its own.

    A longer timeout here would also delay the crash recovery of every other job, which arq derives from the largest one.
    """
    work = asyncio.create_task(asyncio.to_thread(_cleanup, ctx["db_session_factory"]))
    done, _ = await asyncio.wait({work}, timeout=REPORT_AFTER_SECONDS)
    if done:
        return work.result()
    ctx["maintenance_cleanup"] = work  # the event loop only keeps a weak reference
    logger.info("maintenance.cron_continues", extra={"event": "maintenance.cron_continues"})
    return {"status": "running"}
