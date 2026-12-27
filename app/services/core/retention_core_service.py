"""Retention: which days are past their app's time, and deleting them once their totals are stored
(docs/adrs/001)."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.retention_days import days_in_force
from app.core.telemetry import create_service_span
from app.crud.retention_crud import retention_crud
from app.schemas.retention_schema import AppRetention, DueDay


def _first_kept(days: int, now: datetime) -> date:
    """The oldest UTC day kept. Days go whole, so their totals are whole: an event is deleted once
    all of its day is older than the retention, up to a day after the event itself is."""
    return (now - timedelta(days=days)).date()


class RetentionCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def report(
        self, server_days: int | None, now: datetime | None = None
    ) -> list[AppRetention]:
        """What each app holds, and how much of it is past its retention, were the server's setting
        `server_days`. Reads only."""
        with create_service_span("RetentionCoreService", "report"):
            now = now or datetime.now(UTC)
            apps = {
                row.app_id: row for row in await retention_crud.app_retentions(self.db)
            }
            stored = await retention_crud.stored_events(self.db)
            in_force = {
                app_id: days_in_force(
                    apps[app_id].retention_days if app_id in apps else None, server_days
                )
                for app_id in [*apps, *sorted(stored.keys() - apps.keys())]
            }
            past: dict[str, int] = {}
            for app_id, _, events in await retention_crud.days_before(
                self.db,
                {a: _first_kept(d, now) for a, d in in_force.items() if d is not None},
            ):
                past[app_id] = past.get(app_id, 0) + events
            totals = await retention_crud.totals_days(self.db)
            lines = []
            for app_id, days in in_force.items():
                app = apps.get(app_id)
                events, oldest = stored.get(app_id, (0, None))
                lines.append(
                    AppRetention(
                        app_id=app_id,
                        name=app.name if app else None,
                        deleted=app is not None and app.deleted_at is not None,
                        own_setting=app is not None and app.retention_days is not None,
                        days=days,
                        events=events,
                        oldest=oldest,
                        past_retention=past.get(app_id, 0),
                        days_stored=totals.get(app_id, 0),
                    )
                )
            return lines

    async def _in_force(self, app_id: str) -> int | None:
        with create_service_span("RetentionCoreService", "_in_force", app_id=app_id):
            own = await retention_crud.own_retention(self.db, app_id)
            return days_in_force(own, settings.EVENT_RETENTION_DAYS)

    async def due_days(self, now: datetime) -> list[DueDay]:
        """Every app's days past its retention, oldest first."""
        with create_service_span("RetentionCoreService", "due_days"):
            own = {
                row.app_id: row.retention_days
                for row in await retention_crud.app_retentions(self.db)
            }
            first_kept = {}
            for app_id in await retention_crud.stored_events(self.db):
                days = days_in_force(own.get(app_id), settings.EVENT_RETENTION_DAYS)
                if days is not None:
                    first_kept[app_id] = _first_kept(days, now)
            return [
                DueDay(app_id=app_id, day=day, events=events)
                for app_id, day, events in await retention_crud.days_before(
                    self.db, first_kept
                )
            ]

    async def purge_day(self, app_id: str, day: date, now: datetime) -> int | None:
        """Store the day's totals and delete its events, in the caller's one transaction; the events
        deleted. The retention is read again here, so an app set to keep everything while a pass runs
        keeps what is left. None when another process is purging."""
        with create_service_span("RetentionCoreService", "purge_day", app_id=app_id):
            if not await retention_crud.try_lock(self.db):
                return None
            days = await self._in_force(app_id)
            if days is None or day >= _first_kept(days, now):
                return 0
            await retention_crud.share_app(self.db, app_id)
            await retention_crud.store_totals(self.db, app_id, day)
            return await retention_crud.delete_day(self.db, app_id, day)

    async def purge_devices(self, now: datetime) -> int:
        """Delete the devices not seen within their app's retention; the rows deleted."""
        with create_service_span("RetentionCoreService", "purge_devices"):
            deleted = 0
            for app_id in await retention_crud.device_apps(self.db):
                days = await self._in_force(app_id)
                if days is not None:
                    deleted += await retention_crud.delete_devices_before(
                        self.db, app_id, _first_kept(days, now)
                    )
            return deleted

    async def stored_totals(self) -> list[dict[str, Any]]:
        """Every day whose totals are stored, for the download."""
        with create_service_span("RetentionCoreService", "stored_totals"):
            return await retention_crud.totals(self.db)
