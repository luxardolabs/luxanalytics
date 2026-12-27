"""Everything stored about one person's id: finding it and deleting it (docs/adrs/001)."""

from typing import Any

from sqlalchemy import (
    ColumnElement,
    Delete,
    Row,
    delete,
    func,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core.constants import VISITOR_NOT_KEPT
from app.crud._event_predicates import PATH_LENGTH, page_view_key
from app.crud._planning import never_row_by_row
from app.crud._website_lock import hold_websites
from app.db.soft_delete import INCLUDE_DELETED
from app.models.app_model import App
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit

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
        """Delete every event that carries the id, its device rows, the row of any device whose
        every event carries it, and each website visit it had a part in. Returns (events, devices) deleted. The devices go first, while their
        events still say whose they are, and in SQL: a client chooses how many a user id is on."""
        about = _about(person, app_id)
        # Only a website has rows to hold: another app's posts never wait. One named is held even
        # when nothing of theirs is in it yet: a post still open may be about to change that.
        where = (
            App.app_id == app_id
            if app_id
            else App.app_id.in_(select(Event.app_id).where(*about))
        )
        websites = (
            select(App.app_id)
            .where(App.kind == AppKind.WEB, where)
            .distinct()
            .execution_options(**{INCLUDE_DELETED: True})
        )
        held = (await db.scalars(websites)).all()
        await hold_websites(db, held)
        # A website not held may take the person's first event meanwhile: it is left as it is, whole.
        others = select(App.app_id).where(
            App.kind == AppKind.WEB, App.app_id.notin_(held)
        )
        others = others.execution_options(**{INCLUDE_DELETED: True})
        left = (await db.scalars(others)).all()
        about.append(Event.app_id.notin_(left))
        own = [Device.device_id == person, Device.app_id.notin_(left)]
        if app_id:
            own.append(Device.app_id == app_id)
        devices = await _delete(db, delete(Device).where(*own), Device.device_id)
        # Joined, never an IN list under an OR: that is scanned once per device when it is long.
        used = (
            select(Event.app_id, Event.device_id)
            .where(*about, Event.device_id.isnot(None))
            .distinct()
            .cte("used")
        )
        someone_elses = select(Event.id).where(
            Event.app_id == Device.app_id,
            Event.device_id == Device.device_id,
            Event.user_id.is_distinct_from(person),
        )
        emptied = delete(Device).where(
            Device.app_id == used.c.app_id,
            Device.device_id == used.c.device_id,
            ~someone_elses.exists(),
        )
        devices += await _delete(db, emptied, Device.device_id)
        visited = (
            select(Event.app_id, Event.session_id)
            .where(*about, Event.session_id.isnot(None))
            .distinct()
            .cte("visited")
        )
        # An event of no visit has a part in a page view alone.
        seen = (
            select(
                Event.app_id,
                page_view_key(
                    Event.properties["view_id"].astext,
                    Event.session_id,
                    Event.device_id,
                    func.left(Event.properties["screen"].astext, PATH_LENGTH),
                    Event.id,
                    Event.properties[VISITOR_NOT_KEPT].astext.is_(None),
                ).label("view_key"),
            )
            .where(*about)
            .distinct()
            .cte("seen")
        )
        await never_row_by_row(db)
        await db.execute(
            delete(PageView).where(
                PageView.app_id == seen.c.app_id, PageView.view_key == seen.c.view_key
            )
        )
        for table in (PageView, Visit):
            theirs = [table.visitor_id == person, table.app_id.notin_(left)]
            if app_id:
                theirs.append(table.app_id == app_id)
            await db.execute(delete(table).where(*theirs))
            await db.execute(
                delete(table).where(
                    table.app_id == visited.c.app_id,
                    table.session_id == visited.c.session_id,
                )
            )
        events = await _delete(db, delete(Event).where(*about), Event.id)
        return events, devices


erasure_crud = ErasureCRUD()
