"""Everything stored about one person's id: finding it and deleting it (docs/adrs/001)."""

from typing import Any

from sqlalchemy import (
    ColumnElement,
    Delete,
    Row,
    and_,
    delete,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.models.device_model import Device
from app.models.event_model import Event

LINKED_IDS_SHOWN = 50


def _about(person: str, app_id: str | None) -> list[ColumnElement[bool]]:
    """The events that carry the id, as a device (a website's visitor is one) or as a user."""
    conditions = [or_(Event.device_id == person, Event.user_id == person)]
    if app_id:
        conditions.append(Event.app_id == app_id)
    return conditions


async def _delete(
    db: AsyncSession, statement: Delete, key: InstrumentedAttribute[Any]
) -> int:
    """Run the delete; the rows deleted."""
    deleted = statement.returning(key).cte("deleted")
    return (await db.execute(select(func.count()).select_from(deleted))).scalar_one()


class ErasureCRUD:
    async def events_by_app(
        self, db: AsyncSession, person: str, app_id: str | None
    ) -> list[Row[str, int]]:
        """(app_id, events that carry the id)."""
        result = await db.execute(
            select(Event.app_id, func.count(Event.id))
            .where(*_about(person, app_id))
            .group_by(Event.app_id)
            .order_by(Event.app_id)
        )
        return list(result.all())

    async def device_apps(
        self, db: AsyncSession, person: str, app_id: str | None
    ) -> list[str]:
        """The apps holding a device row under the id."""
        query = select(Device.app_id).where(Device.device_id == person)
        if app_id:
            query = query.where(Device.app_id == app_id)
        return list((await db.execute(query.order_by(Device.app_id))).scalars().all())

    async def linked_ids(
        self, db: AsyncSession, person: str, app_id: str | None, offset: int
    ) -> list[str]:
        """Other ids on the same events, the busiest first: the devices a user signed in on, the users
        of a device. They may be the same person's, whose events from before a sign-in carry no user
        id. One more than LINKED_IDS_SHOWN when there are more: a client chooses its ids, so it can
        put any number of them beside someone else's."""
        about = _about(person, app_id)
        carried = (
            select(Event.device_id.label("other"))
            .where(*about)
            .union_all(select(Event.user_id.label("other")).where(*about))
            .subquery()
        )
        result = await db.execute(
            select(carried.c.other)
            .where(carried.c.other.isnot(None), carried.c.other.notin_(["", person]))
            .group_by(carried.c.other)
            .order_by(func.count().desc(), carried.c.other)
            .offset(offset)
            .limit(LINKED_IDS_SHOWN + 1)
        )
        others: list[str | None] = list(result.scalars())
        return [other for other in others if other is not None]

    async def erase(
        self, db: AsyncSession, person: str, app_id: str | None
    ) -> tuple[int, int]:
        """Delete every event that carries the id, its device rows, and the row of any device whose
        every event carries it. Returns (events, devices) deleted. The devices go first, while their
        events still say whose they are, and in SQL: a client chooses how many a user id is on."""
        about = _about(person, app_id)
        on_the_events = (
            select(Event.app_id, Event.device_id)
            .where(*about, Event.device_id.isnot(None))
            .distinct()
        )
        someone_elses = select(Event.id).where(
            Event.app_id == Device.app_id,
            Event.device_id == Device.device_id,
            Event.device_id != person,
            Event.user_id.is_distinct_from(person),
        )
        own = [Device.device_id == person]
        if app_id:
            own.append(Device.app_id == app_id)
        devices = await _delete(
            db,
            delete(Device).where(
                or_(
                    and_(*own),
                    and_(
                        tuple_(Device.app_id, Device.device_id).in_(on_the_events),
                        ~someone_elses.exists(),
                    ),
                )
            ),
            Device.device_id,
        )
        events = await _delete(db, delete(Event).where(*about), Event.id)
        return events, devices


erasure_crud = ErasureCRUD()
