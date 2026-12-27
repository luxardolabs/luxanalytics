"""Writes `visits` and `page_views` from a website's events (docs/adrs/005).

Every column is a sum, a least, a greatest, or what the first or last event says, so the rows come out the
same in whatever order, and in however many requests, the events arrive."""

from collections.abc import Collection, Sequence
from functools import cache
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    String,
    Subquery,
    Text,
    Update,
    and_,
    bindparam,
    case,
    cast,
    column,
    delete,
    func,
    null,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import SCRIPT_FAILED, VISITOR_NOT_KEPT
from app.core.visible_text import DRAWN
from app.crud._event_predicates import (
    ACTION_NAMES,
    ACTIONS,
    PATH_LENGTH,
    VIEWED,
    action_done,
    label_of,
    number_or_null,
    page_view_key,
)
from app.crud._website_lock import hold_websites, share_website
from app.models.base_model import Base
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit

LONGEST_POST_WAIT_MS = 1000
# A sender can name actions without end.
DID_KEPT = 50

LEFT = "page_left"

# What of the first page view a visit keeps, beside its page and device type.
_ARRIVAL = (
    "host",
    "referrer_host",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "country",
    "region",
    "city",
    "browser",
    "os",
)
# The largest reported counts: a later `leave` repeats what an earlier one said, and it only grows.
_LARGEST = (
    "scroll_pct",
    "load_ms",
    "ttfb_ms",
    "fcp_ms",
    "lcp_ms",
    "inp_ms",
    "cls",
)


# `did` is written by itself (_merge_did).
_VISIT_COLUMNS = [c for c in Visit.__table__.columns if c.name != "did"]


def _chosen(some: bool) -> ColumnElement[bool]:
    """The events of the website `site`, or `some` of them, those of `added`."""
    # By id alone, or a planner with old statistics reads all of the site's events for one post's.
    return (
        Event.id.in_(bindparam("added", expanding=True))
        if some
        else Event.app_id == bindparam("site")
    )


def _sent(some: bool) -> Subquery:
    """The events of the website `site`, or `some` of them, those of `added`, as columns. A page with
    nothing visible in its path is no page: `path` is NULL."""
    # Read once per event: each `->>` would unpack all of an event's properties again.
    keys = ("screen", "view_id", VISITOR_NOT_KEPT, "status", "visible_ms")
    said = (
        func.jsonb_to_record(
            case(
                (func.jsonb_typeof(Event.properties) == "object", Event.properties),
                else_=func.jsonb_build_object(),
            )
        )
        .table_valued(
            *(column(key, Text) for key in (*keys, *_LARGEST, *_ARRIVAL)), name="said"
        )
        .render_derived(with_types=True)
    )
    path = func.left(said.c.screen, PATH_LENGTH)
    return (
        select(
            Event.id,
            Event.name,
            Event.timestamp,
            Event.received_at,
            func.nullif(Event.session_id, "").label("session_id"),
            func.nullif(Event.device_id, "").label("visitor_id"),
            said.c[VISITOR_NOT_KEPT].is_(None).label("kept"),
            case((path.regexp_match(DRAWN), path), else_=null()).label("path"),
            said.c.view_id,
            case(
                (
                    said.c.status.regexp_match("^[1-5][0-9]{2}$"),
                    cast(said.c.status, Integer),
                ),
                else_=null(),
            ).label("status"),
            case(
                # Whole, so that a sum of them is the same in any order.
                (Event.name == LEFT, func.round(number_or_null(said.c.visible_ms))),
                else_=null(),
            ).label("visible_ms"),
            *(
                case(
                    (Event.name == LEFT, number_or_null(said.c[key])), else_=null()
                ).label(key)
                for key in _LARGEST
            ),
            *(label_of(said.c[key]).label(key) for key in _ARRIVAL),
            label_of(Event.device_type).label("device_type"),
        )
        .select_from(Event)
        .join(said, true())
        .where(_chosen(some), Event.name != SCRIPT_FAILED)
        # Kept apart, or the planner sorts the values as sent and cuts them afterwards.
        .offset(0)
        .subquery("sent")
    )


def _page_views(some: bool) -> Select[Any]:
    sent = _sent(some)
    key = page_view_key(
        sent.c.view_id, sent.c.session_id, sent.c.visitor_id, sent.c.path, sent.c.id
    )
    viewed = sent.c.name == VIEWED
    rows = (
        select(
            bindparam("site", type_=String).label("app_id"),
            key.label("view_key"),
            *(sent.c[name] for name in ("path", "session_id", "visitor_id", "status")),
            sent.c.kept.label("visitor_kept"),
            func.count().filter(viewed).over(partition_by=key).label("views"),
            sent.c.timestamp.label("viewed_at"),
            sent.c.id.label("first_event_id"),
            func.min(sent.c.received_at).over(partition_by=key).label("received_at"),
            func.sum(sent.c.visible_ms).over(partition_by=key).label("visible_ms"),
            *(
                func.max(sent.c[name]).over(partition_by=key).label(name)
                for name in _LARGEST
            ),
            func.row_number()
            .over(
                partition_by=key, order_by=(viewed.desc(), sent.c.timestamp, sent.c.id)
            )
            .label("nth"),
        )
        .where(sent.c.path.isnot(None), sent.c.name.in_((VIEWED, LEFT)))
        .subquery("rows")
    )
    return (
        select(*(rows.c[c.name] for c in PageView.__table__.columns))
        .where(rows.c.nth == 1)
        # One key order for every request, or two sharing keys could deadlock.
        .order_by(rows.c.view_key)
    )


def _visits(some: bool) -> Select[Any]:
    sent = _sent(some)
    viewed = and_(sent.c.name == VIEWED, sent.c.path.isnot(None))
    visit = sent.c.session_id
    latest = (viewed.desc(), sent.c.timestamp.desc(), sent.c.id.desc())
    page = case((viewed, sent.c.path), else_=null())
    rows = (
        select(
            bindparam("site", type_=String).label("app_id"),
            sent.c.session_id,
            sent.c.visitor_id,
            sent.c.timestamp.label("started_at"),
            sent.c.id.label("first_event_id"),
            func.first_value(sent.c.timestamp)
            .over(partition_by=visit, order_by=latest)
            .label("ended_at"),
            func.first_value(sent.c.id)
            .over(partition_by=visit, order_by=latest)
            .label("last_event_id"),
            func.min(sent.c.received_at).over(partition_by=visit).label("received_at"),
            func.count().filter(viewed).over(partition_by=visit).label("page_views"),
            func.count()
            .filter(sent.c.name.in_(ACTIONS))
            .over(partition_by=visit)
            .label("actions"),
            func.sum(sent.c.visible_ms).over(partition_by=visit).label("visible_ms"),
            page.label("entry"),
            func.first_value(page)
            .over(partition_by=visit, order_by=latest)
            .label("exit"),
            *(sent.c[name] for name in (*_ARRIVAL, "device_type")),
            func.row_number()
            .over(
                partition_by=visit,
                order_by=(viewed.desc(), sent.c.timestamp, sent.c.id),
            )
            .label("nth"),
        )
        .where(
            sent.c.kept, sent.c.session_id.isnot(None), sent.c.visitor_id.isnot(None)
        )
        .subquery("rows")
    )
    return (
        select(*(rows.c[c.name] for c in _VISIT_COLUMNS))
        .where(rows.c.nth == 1)
        .order_by(rows.c.session_id)
    )


def _added(ours: ColumnElement[Any], new: ColumnElement[Any]) -> ColumnElement[Any]:
    """The sum; NULL only when neither says anything."""
    return func.coalesce(ours + new, ours, new)


def _either(
    new_wins: ColumnElement[bool], ours: Any, new: Any, names: Sequence[str]
) -> dict[str, ColumnElement[Any]]:
    return {name: case((new_wins, new[name]), else_=ours[name]) for name in names}


# Built once each: making one takes longer than running it for a post's events.
@cache
def _merge_page_views(some: bool) -> Insert:
    table = Base.metadata.tables["page_views"]
    insert = pg_insert(table).from_select(
        [c.name for c in table.columns], _page_views(some)
    )
    ours, new = table.c, insert.excluded
    # The one with a view comes first, then the earlier.
    first = tuple_(new.views == 0, new.viewed_at, new.first_event_id) < tuple_(
        ours.views == 0, ours.viewed_at, ours.first_event_id
    )
    return insert.on_conflict_do_update(
        index_elements=["app_id", "view_key"],
        set_={
            "views": ours.views + new.views,
            "received_at": func.least(ours.received_at, new.received_at),
            "visible_ms": _added(ours.visible_ms, new.visible_ms),
            **{n: func.greatest(ours[n], new[n]) for n in _LARGEST},
            **_either(
                first,
                ours,
                new,
                ("visitor_kept", "viewed_at", "first_event_id", "status"),
            ),
        },
    )


@cache
def _merge_visits(some: bool) -> Insert:
    table = Base.metadata.tables["visits"]
    insert = pg_insert(table).from_select(
        [c.name for c in _VISIT_COLUMNS], _visits(some)
    )
    ours, new = table.c, insert.excluded
    first = tuple_(new.page_views == 0, new.started_at, new.first_event_id) < (
        tuple_(ours.page_views == 0, ours.started_at, ours.first_event_id)
    )
    last = tuple_(new.page_views > 0, new.ended_at, new.last_event_id) > (
        tuple_(ours.page_views > 0, ours.ended_at, ours.last_event_id)
    )
    return insert.on_conflict_do_update(
        index_elements=["app_id", "session_id"],
        set_={
            "page_views": ours.page_views + new.page_views,
            "actions": ours.actions + new.actions,
            "received_at": func.least(ours.received_at, new.received_at),
            "visible_ms": _added(ours.visible_ms, new.visible_ms),
            **_either(
                first,
                ours,
                new,
                (
                    "visitor_id",
                    "started_at",
                    "first_event_id",
                    "entry",
                    *_ARRIVAL,
                    "device_type",
                ),
            ),
            **_either(last, ours, new, ("ended_at", "last_event_id", "exit")),
        },
    )


@cache
def _merge_did(some: bool) -> Update:
    """Add the names of what was done to the rows _merge_visits left. The first DID_KEPT of all the
    names are the first of each part's first ones, so any order and any batches keep the same."""
    said = (
        func.jsonb_to_record(
            case(
                (func.jsonb_typeof(Event.properties) == "object", Event.properties),
                else_=func.jsonb_build_object(),
            )
        )
        .table_valued(
            *(column(key, Text) for key in (*ACTION_NAMES, VISITOR_NOT_KEPT)),
            name="said",
        )
        .render_derived(with_types=True)
    )
    done = (
        select(
            Event.session_id,
            action_done(*(said.c[key] for key in ACTION_NAMES)).label("name"),
        )
        .select_from(Event)
        .join(said, true())
        .where(
            _chosen(some),
            Event.name.in_(tuple(ACTIONS)),
            said.c[VISITOR_NOT_KEPT].is_(None),
            func.nullif(Event.session_id, "").isnot(None),
            func.nullif(Event.device_id, "").isnot(None),
        )
        .distinct()
        .subquery("done")
    )
    ranked = select(
        done,
        func.row_number()
        .over(partition_by=done.c.session_id, order_by=done.c.name)
        .label("nth"),
    ).subquery("ranked")
    new = (
        select(ranked.c.session_id, func.array_agg(ranked.c.name).label("did"))
        .where(ranked.c.nth <= DID_KEPT)
        .group_by(ranked.c.session_id)
        .subquery("new")
    )
    visits = Base.metadata.tables["visits"]
    each = func.unnest(func.array_cat(visits.c.did, new.c.did)).column_valued("each")
    return (
        update(visits)
        .where(
            visits.c.app_id == bindparam("site"),
            visits.c.session_id == new.c.session_id,
        )
        .values(
            did=func.array(
                select(each)
                .distinct()
                .order_by(each)
                .limit(DID_KEPT)
                .correlate(visits, new)
                .scalar_subquery()
            )
        )
    )


class VisitCRUD:
    async def share(self, db: AsyncSession, app_id: str) -> None:
        """Before a post stores its first row, when it is a website's or no app's yet. It waits for
        LONGEST_POST_WAIT_MS at most: a waiting post keeps a database connection, and one address can
        send enough of them to leave no other app one."""
        await share_website(db, app_id, LONGEST_POST_WAIT_MS)

    async def merge(
        self, db: AsyncSession, app_id: str, event_ids: Collection[UUID] | None
    ) -> None:
        """Add the website's events, each stored once and merged once, to its rows; None is all of
        them."""
        values: dict[str, Any] = {"site": app_id}
        if event_ids is not None:
            values["added"] = list(event_ids)
        for merge in (_merge_page_views, _merge_visits, _merge_did):
            await db.execute(merge(event_ids is not None), values)

    async def rebuild(self, db: AsyncSession, app_id: str) -> None:
        """Write the website's rows again from its events. Its posts wait, and are merged after it."""
        await hold_websites(db, [app_id])
        await db.execute(delete(PageView).where(PageView.app_id == app_id))
        await db.execute(delete(Visit).where(Visit.app_id == app_id))
        await self.merge(db, app_id, None)


visit_crud = VisitCRUD()
