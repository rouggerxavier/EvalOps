"""Worker cron: daily maintenance cleanup (expired rows and traces past their project's retention)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.maintenance.cleanup import _totals, cleanup_deletions, cleanup_expired_traces, run_expired_rows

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


def _cleanup(db_factory, should_stop: Callable[[], bool] = lambda: False) -> dict:
    # Bounded batches, each committed by the cleanup services, so a backlog never runs into job_timeout as one pass.
    now = datetime.now(timezone.utc)
    summaries = []
    try:
        with db_factory() as db:
            while True:
                batch = run_expired_rows(db, now=now, dry_run=False, limit=CLEANUP_BATCH_SIZE)
                summaries.extend(batch)
                # Stop on a batch that deleted nothing: non-expired or unsafe rows stay and would loop forever.
                if not any(s.deleted_rows for s in batch):
                    break
            # Pages through its own windows and commits per trace: skipped traces do not end this pass.
            summaries.append(cleanup_expired_traces(db, now=now, dry_run=False, should_stop=should_stop))
            summaries.append(cleanup_deletions(db, dry_run=False, should_stop=should_stop))
    except Exception as exc:
        # The job may be gone by now, so its result cannot be the only report.
        logger.error("maintenance.cron_failed error=%s", type(exc).__name__, extra={"event": "maintenance.cron_failed"})
        raise
    totals = _totals(summaries)
    logger.info("maintenance.cron_done %s", json.dumps(totals, sort_keys=True), extra={"event": "maintenance.cron_done"})
    return totals


async def maintenance_cleanup_job(ctx: dict) -> dict:
    """A first trace purge can outlast job_timeout: free the job slot and let the thread finish and log on its own.

    A longer timeout here would also delay the crash recovery of every other job, which arq derives from the largest one.
    """
    loop = asyncio.get_running_loop()
    # The process cannot exit before this thread ends. A stopped loop covers every way out, on_shutdown does not:
    # arq skips it when Redis is unreachable.
    work = loop.run_in_executor(None, _cleanup, ctx["db_session_factory"], lambda: not loop.is_running())
    done, _ = await asyncio.wait({work}, timeout=REPORT_AFTER_SECONDS)
    if done:
        return work.result()
    logger.info("maintenance.cron_continues", extra={"event": "maintenance.cron_continues"})
    return {"status": "running"}
