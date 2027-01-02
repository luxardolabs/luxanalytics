"""Retention queries: what is past its time, a day's totals, and the deletes (docs/adrs/001)."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import Date, Row, and_, cast, delete, desc, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import SCREEN_SHOWN, SCRIPT_FAILED, VISITOR_NOT_KEPT
from app.crud._website_lock import share_website
from app.db.soft_delete import INCLUDE_DELETED
from app.models.app_model import App
from app.models.daily_total_model import DailyTotal
from app.models.device_model import Device
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit

# Held by the transaction that deletes a day: one at a time, whichever process runs it.
_PURGE_LOCK = 205_001

# A stored total outlives the people in it, and a path can carry someone's name or a private link.
# A screen fewer visitors than this opened is left out, and an id its browser did not keep counts as
# none: one person would be a new visitor on every page.
MIN_SCREEN_VISITORS = 3
SCREENS_STORED = 50
SCREEN_LENGTH = 255

_UTC_DAY = cast(func.timezone("UTC", Event.received_at), Date)


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, UTC)


class RetentionCRUD:
    async def try_lock(self, db: AsyncSession) -> bool:
        """Take the purge lock until this transaction ends; False when another one holds it."""
        return bool(
            (
                await db.execute(select(func.pg_try_advisory_xact_lock(_PURGE_LOCK)))
            ).scalar_one()
        )

    async def share_app(self, db: AsyncSession, app_id: str) -> None:
        """Before a day of the app is deleted: never while its rows are written again. Its posts go
        on meanwhile."""
        await share_website(db, app_id)

    async def app_retentions(
        self, db: AsyncSession
    ) -> list[Row[str, str, int | None, datetime | None]]:
        """(app_id, name, its own retention_days, deleted_at) of every app, deleted ones too: their
        events are still held."""
        result = await db.execute(
            select(App.app_id, App.name, App.retention_days, App.deleted_at)
            .order_by(App.name, App.app_id)
            .execution_options(**{INCLUDE_DELETED: True})
        )
        return list(result.all())

    async def own_retention(self, db: AsyncSession, app_id: str) -> int | None:
        """The app's own retention_days; None when it has none, or no app holds the id."""
        result = await db.execute(
            select(App.retention_days)
            .where(App.app_id == app_id)
            .execution_options(**{INCLUDE_DELETED: True})
        )
        return result.scalar_one_or_none()

    async def stored_events(self, db: AsyncSession) -> dict[str, tuple[int, datetime]]:
        """{app_id: (events held, when the oldest was received)}, whether or not an app holds the id."""
        result = await db.execute(
            select(
                Event.app_id, func.count(Event.id), func.min(Event.received_at)
            ).group_by(Event.app_id)
        )
        return {app_id: (count, oldest) for app_id, count, oldest in result.all()}

    async def days_before(
        self, db: AsyncSession, first_kept: dict[str, date]
    ) -> list[Row[str, date, int]]:
        """(app_id, day, events) for each app's days before the first one it keeps, oldest first."""
        if not first_kept:
            return []
        result = await db.execute(
            select(Event.app_id, _UTC_DAY.label("day"), func.count(Event.id))
            .where(
                or_(
                    *(
                        and_(
                            Event.app_id == app_id, Event.received_at < _day_start(day)
                        )
                        for app_id, day in first_kept.items()
                    )
                )
            )
            .group_by(Event.app_id, _UTC_DAY)
            .order_by(_UTC_DAY, Event.app_id)
        )
        return list(result.all())

    async def store_totals(self, db: AsyncSession, app_id: str, day: date) -> None:
        """Write the day's totals. A day already written stays as it is: what is left of it in the
        events table is no longer the whole day."""
        on_the_day = and_(
            Event.app_id == app_id,
            Event.received_at >= _day_start(day),
            Event.received_at < _day_start(day + timedelta(days=1)),
        )
        by_someone = Event.name.not_in((SCRIPT_FAILED, SCREEN_SHOWN))
        totals = (
            await db.execute(
                select(
                    func.count(Event.id).label("events"),
                    func.count(func.distinct(func.nullif(Event.device_id, "")))
                    .filter(by_someone)
                    .label("visitors"),
                    func.count(func.distinct(func.nullif(Event.session_id, "")))
                    .filter(by_someone)
                    .label("visits"),
                ).where(on_the_day)
            )
        ).one()
        if not totals.events:
            return
        screen = func.left(Event.properties["screen"].astext, SCREEN_LENGTH)
        screens = (
            await db.execute(
                select(screen.label("screen"), func.count(Event.id).label("views"))
                .where(on_the_day, Event.name == "screen_viewed", screen != "")
                .group_by(screen)
                .having(
                    func.count(func.distinct(func.nullif(Event.device_id, ""))).filter(
                        Event.properties[VISITOR_NOT_KEPT].astext.is_(None)
                    )
                    >= MIN_SCREEN_VISITORS
                )
                .order_by(desc("views"), screen)
                .limit(SCREENS_STORED)
            )
        ).all()
        await db.execute(
            pg_insert(DailyTotal)
            .values(
                app_id=app_id,
                day=day,
                events=totals.events,
                visitors=totals.visitors,
                visits=totals.visits,
                screens=[{"screen": s.screen, "views": s.views} for s in screens],
                stored_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=["app_id", "day"])
        )

    async def delete_day(self, db: AsyncSession, app_id: str, day: date) -> int:
        """Delete the app's events of one day whose totals are stored, and a website's page views and
        visits that began by the end of it; the events deleted."""
        stored = (
            select(DailyTotal.day)
            .where(DailyTotal.app_id == app_id, DailyTotal.day == day)
            .exists()
        )
        for table, key in ((PageView, PageView.view_key), (Visit, Visit.session_id)):
            begun = (
                table.app_id == app_id,
                table.received_at < _day_start(day + timedelta(days=1)),
                stored,
            )
            # In the order posts take them, or the two could deadlock.
            rows = select(key).where(*begun).order_by(key).with_for_update()
            await db.execute(select(func.count()).select_from(rows.subquery()))
            await db.execute(delete(table).where(*begun))
        deleted = (
            delete(Event)
            .where(
                Event.app_id == app_id,
                Event.received_at >= _day_start(day),
                Event.received_at < _day_start(day + timedelta(days=1)),
                stored,
            )
            .returning(Event.id)
            .cte("deleted")
        )
        result = await db.execute(select(func.count()).select_from(deleted))
        return result.scalar_one()

    async def delete_devices_before(
        self, db: AsyncSession, app_id: str, first_kept: date
    ) -> int:
        """Delete the app's devices last seen before `first_kept`; the rows deleted. last_seen is the
        received_at of a device's newest event, so none of its events is left."""
        deleted = (
            delete(Device)
            .where(Device.app_id == app_id, Device.last_seen < _day_start(first_kept))
            .returning(Device.device_id)
            .cte("deleted")
        )
        result = await db.execute(select(func.count()).select_from(deleted))
        return result.scalar_one()

    async def device_apps(self, db: AsyncSession) -> list[str]:
        """Every app id a device row names."""
        return list(
            (await db.execute(select(Device.app_id).distinct())).scalars().all()
        )

    async def totals_days(self, db: AsyncSession) -> dict[str, int]:
        """{app_id: days whose totals are stored}."""
        result = await db.execute(
            select(DailyTotal.app_id, func.count()).group_by(DailyTotal.app_id)
        )
        return dict(result.all())

    async def totals(self, db: AsyncSession) -> list[dict[str, Any]]:
        """Every stored day of every app, by app and day."""
        result = await db.execute(
            select(DailyTotal).order_by(DailyTotal.app_id, DailyTotal.day)
        )
        return [
            {
                "app_id": total.app_id,
                "day": total.day.isoformat(),
                "events": total.events,
                "visitors": total.visitors,
                "visits": total.visits,
                "screens": total.screens,
            }
            for total in result.scalars()
        ]


retention_crud = RetentionCRUD()
