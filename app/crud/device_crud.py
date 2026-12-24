"""Device CRUD — all device table queries."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Row, and_, desc, func, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.models.device_model import Device
from app.models.event_model import Event

# WHERE clauses, ANDed by each query (crud modules import no other crud module).
Conditions = list[ColumnElement[bool]]


class DeviceCRUD:
    """All database queries against the devices table."""

    def _time_filters(self, hours: int = 0, app_id: str | None = None) -> Conditions:
        """Build WHERE conditions for devices table (last_seen based)."""
        filters: Conditions = []
        if hours and hours > 0:
            cutoff = datetime.now(UTC) - timedelta(hours=hours)
            filters.append(Device.last_seen >= cutoff)
        if app_id:
            filters.append(Device.app_id == app_id)
        return filters

    async def count_by_field[T](
        self,
        db: AsyncSession,
        column: InstrumentedAttribute[T | None],
        app_id: str | None = None,
        hours: int = 0,
        limit: int = 20,
    ) -> list[tuple[T, int]]:
        """GROUP BY a devices table column. Returns [(value, count of devices)]. A row is one app's
        install, so across all apps a phone running two of them is counted once."""
        filters = self._time_filters(hours, app_id) + [column.isnot(None)]
        query = (
            select(column, func.count(func.distinct(Device.device_id)).label("cnt"))
            .where(and_(true(), *filters))
            .group_by(column)
            .order_by(desc("cnt"))
            .limit(limit)
        )
        result = await db.execute(query)
        return [(value, count) for value, count in result.all() if value is not None]

    async def testflight_stats(
        self,
        db: AsyncSession,
        app_id: str | None = None,
        hours: int = 0,
    ) -> dict[str, int]:
        """TestFlight vs App Store installs: TestFlight is a fact about one app's install, so a
        phone with a TestFlight build of one app and the store build of another counts in both."""
        filters = self._time_filters(hours, app_id)
        query = select(
            func.count().filter(Device.is_testflight.is_(True)).label("testflight"),
            func.count()
            .filter(Device.is_testflight.is_(False) | Device.is_testflight.is_(None))
            .label("appstore"),
        )
        if filters:
            query = query.where(and_(true(), *filters))
        result = (await db.execute(query)).one()
        return {"testflight": result.testflight, "appstore": result.appstore}

    async def get_details_with_event_counts(
        self,
        db: AsyncSession,
        app_id: str | None = None,
        hours: int = 0,
        limit: int = 50,
    ) -> list[Row[Device, int | None, int | None]]:
        """Device details joined with event counts (None for a device with no events in range)."""
        # Event counts subquery — also filtered by time
        event_filters: Conditions = [Event.device_id.isnot(None)]
        if hours and hours > 0:
            cutoff = datetime.now(UTC) - timedelta(hours=hours)
            event_filters.append(Event.received_at >= cutoff)
        if app_id:
            event_filters.append(Event.app_id == app_id)

        event_count_subq = (
            select(
                Event.app_id,
                Event.device_id,
                func.count(Event.id).label("total_events"),
                func.count(func.distinct(Event.name)).label("event_types"),
            )
            .where(and_(true(), *event_filters))
            .group_by(Event.app_id, Event.device_id)
            .subquery()
        )

        device_filters = self._time_filters(hours, app_id)
        query = (
            select(
                Device, event_count_subq.c.total_events, event_count_subq.c.event_types
            )
            .outerjoin(
                event_count_subq,
                and_(
                    Device.app_id == event_count_subq.c.app_id,
                    Device.device_id == event_count_subq.c.device_id,
                ),
            )
            .order_by(desc(event_count_subq.c.total_events))
            .limit(limit)
        )
        if device_filters:
            query = query.where(and_(true(), *device_filters))
        result = await db.execute(query)
        return list(result.all())

    async def upsert(self, db: AsyncSession, device_data: dict[str, Any]) -> None:
        """Insert the device, or refresh it from this event. A key the event did not send (None)
        keeps the value the device already has rather than erasing it."""
        sent_platform = device_data["platform"]
        stmt = pg_insert(Device).values(
            **{**device_data, "platform": sent_platform or "ios"}
        )
        kept = (
            "os_version",
            "app_version",
            "build_number",
            "device_model",
            "device_type",
            "is_testflight",
            "locale",
            "timezone",
            "screen_resolution",
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["app_id", "device_id"],
            set_={
                "last_seen": device_data["last_seen"],
                **{
                    column: func.coalesce(
                        stmt.excluded[column], Device.__table__.c[column]
                    )
                    for column in kept
                },
                # The insert's default never replaces the platform the device already has.
                **({"platform": sent_platform} if sent_platform else {}),
            },
        )
        await db.execute(stmt)


device_crud = DeviceCRUD()
