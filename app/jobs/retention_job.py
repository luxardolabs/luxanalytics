"""The daily retention pass, run inside the app's one process (docs/adrs/001)."""

import asyncio
import logging
from datetime import UTC, datetime

from app.core.config import settings
from app.core.telemetry import create_service_span
from app.db.database import get_db_context
from app.services.core.retention_core_service import RetentionCoreService

logger = logging.getLogger(__name__)

# After a start, so a wrong number can still be taken back and a deploy is not slowed.
FIRST_PASS_SECONDS = 600
PASS_SECONDS = 86_400
RETRY_SECONDS = 3_600


async def run_pass(now: datetime | None = None) -> int:
    """Delete what is past its app's retention; the events deleted. Each day is a transaction of its
    own, its totals with it, so a pass cut short leaves only whole days behind."""
    with create_service_span("Jobs", "retention", root=True):
        now = now or datetime.now(UTC)
        async with get_db_context() as db:
            due = await RetentionCoreService(db).due_days(now)
        events = 0
        for item in due:
            async with get_db_context() as db:
                deleted = await RetentionCoreService(db).purge_day(
                    item.app_id, item.day, now
                )
            if deleted is None:
                logger.info("Retention pass left to the process already running one")
                return events
            events += deleted
        async with get_db_context() as db:
            devices = await RetentionCoreService(db).purge_devices(now)
        if events or devices:
            logger.info(
                "Retention pass finished",
                extra={
                    "events_deleted": events,
                    "devices_deleted": devices,
                    "app_days": len(due),
                },
            )
        return events


async def _pass_or_log() -> bool:
    """One pass; False when it failed. The next one starts where it stopped."""
    try:
        await run_pass()
    except (
        Exception
    ):  # swallow: logged, and tried again within the hour (added 2026-12-26)
        logger.exception("Retention pass failed")
        return False
    return True


async def _run_forever() -> None:
    await asyncio.sleep(FIRST_PASS_SECONDS)
    while True:
        done = await _pass_or_log()
        await asyncio.sleep(PASS_SECONDS if done else RETRY_SECONDS)


def start_retention() -> asyncio.Task[None]:
    """Start the daily pass, and log what the server's setting is."""
    days = settings.EVENT_RETENTION_DAYS
    if days is None:
        logger.info(
            "EVENT_RETENTION_DAYS is not set: events are kept for ever, except in an app with a "
            "retention of its own"
        )
    else:
        logger.info(
            "Events past their retention are deleted daily",
            extra={"event_retention_days": days},
        )
    return asyncio.create_task(_run_forever(), name="retention")


async def stop_retention(task: asyncio.Task[None]) -> None:
    """End the pass: the day it is on rolls back, and the next start's pass does it again."""
    task.cancel()
    await asyncio.wait({task})
