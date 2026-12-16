"""Worker cron: advances accepted project and organization deletions (D3)."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from app.domain.services.deletion_service import due_deletions, run_deletion

logger = logging.getLogger("evalops.worker.deletion")

TIME_BUDGET_SECONDS = 200  # below arq's default job_timeout, with room to finish the batch in progress


def _run(db_factory, should_stop: Callable[[], bool]) -> dict[str, str]:
    results: dict[str, str] = {}
    with db_factory() as db:
        for deletion_id in due_deletions(db, include_blocked=False):
            if should_stop():
                break
            try:
                results[deletion_id] = run_deletion(db, deletion_id, should_stop)
            except Exception as exc:  # noqa: BLE001 — one broken deletion must not stop the others
                db.rollback()
                results[deletion_id] = "error"
                logger.error("deletion.failed deletion_id=%s error=%s", deletion_id, type(exc).__name__,
                             extra={"event": "deletion.failed"})
    return results


async def run_deletions_job(ctx: dict) -> dict[str, str]:
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    return await asyncio.to_thread(_run, ctx["db_session_factory"],
                                   lambda: time.monotonic() > deadline or not loop.is_running())
