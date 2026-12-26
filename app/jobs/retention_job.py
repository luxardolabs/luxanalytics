"""The daily retention pass, run inside the app's one process (docs/adrs/001)."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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
# The longest one transaction of a pass may take. A database connection that goes silent (its host is
# gone, a firewall forgot it) answers nothing and closes nothing: only this ends the wait.
STEP_SECONDS = 900


@asynccontextmanager
async def _step() -> AsyncIterator[RetentionCoreService]:
    """One transaction of the pass, ended with TimeoutError after STEP_SECONDS."""
    async with asyncio.timeout(STEP_SECONDS), get_db_context() as db:
        yield RetentionCoreService(db)


async def run_pass(now: datetime | None = None) -> int | None:
    """Delete what is past its app's retention; the events deleted, or None when another process was
    already doing it. Each day is a transaction of its
    own, its totals with it, so a pass cut short leaves only whole days behind."""
    with create_service_span("Jobs", "retention", root=True):
        now = now or datetime.now(UTC)
        async with _step() as retention:
            due = await retention.due_days(now)
        events = 0
        for item in due:
            async with _step() as retention:
                deleted = await retention.purge_day(item.app_id, item.day, now)
            if deleted is None:
                logger.info("Retention pass left to the process already running one")
                return None
            events += deleted
        async with _step() as retention:
            devices = await retention.purge_devices(now)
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
    """One pass; False when it failed or was left to another process, whose connection may be dead.
    The next one starts where it stopped."""
    try:
        return await run_pass() is not None
    except (
        Exception
    ):  # swallow: logged, and tried again within the hour (added 2026-12-26)
        logger.exception("Retention pass failed")
        return False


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
