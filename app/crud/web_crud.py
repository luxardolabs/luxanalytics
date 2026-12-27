"""Website queries: visitors, visits, pages and page timing, from `visits` and `page_views`, which
visit_crud makes from the events the beacon sends.

A visit is a `session_id`, a visitor a `device_id`. A browser that keeps no ids (VISITOR_NOT_KEPT) has
new ones on every page, so its page views are counted as views and make no visitor and no visit. Visits
and page views are in a time range by when they began.

A filter picks whole visits: with one, the page views are every one of the visits it picks, and those of
a browser that keeps no ids, which has no visit, are left out."""

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Integer,
    Row,
    SQLColumnExpression,
    Subquery,
    Text,
    and_,
    case,
    cast,
    desc,
    func,
    literal,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.visible_text import DRAWN
from app.crud._event_predicates import (
    ACTIONS,
    PATH_LENGTH,
    Conditions,
    bucket_of,
)
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.schemas.web_analytics_schema import NO_REFERRER, WebSelection

PAGES_SHOWN = 50
VALUES_SHOWN = 10
TRANSITIONS_SHOWN = 50
# One visit's page views, and as many of its actions: a sender can make them without end.
STEPS_SHOWN = 200
# The statuses of a page that is not there.
MISSING = (404, 410)

# What each `leave` reports of its page load: milliseconds, but for the layout shift score.
TIMINGS = {
    "load_ms": PageView.load_ms,
    "ttfb_ms": PageView.ttfb_ms,
    "lcp_ms": PageView.lcp_ms,
    "inp_ms": PageView.inp_ms,
    "cls": PageView.cls,
}

# Of a browser that keeps its ids: the page views that make visitors and visits.
_KEPT = and_(
    PageView.visitor_kept,
    PageView.session_id.isnot(None),
    PageView.visitor_id.isnot(None),
)


def _joined(
    separator: str, *values: SQLColumnExpression[Any]
) -> ColumnElement[str | None]:
    return func.nullif(func.concat_ws(separator, *values), "")


# What each breakdown shows for a visit. NULL is no value, and leaves the visit out.
_BREAKDOWNS: dict[str, ColumnElement[Any]] = {
    "entry": Visit.entry.expression,
    "exit": Visit.exit.expression,
    "referrer": func.coalesce(Visit.referrer_host, NO_REFERRER),
    "campaign": _joined(" / ", Visit.utm_source, Visit.utm_medium, Visit.utm_campaign),
    "country": Visit.country.expression,
    "city": case(
        (Visit.city.isnot(None), _joined(", ", Visit.city, Visit.region, Visit.country))
    ),
    "browser": Visit.browser.expression,
    "os": Visit.os.expression,
    "device_type": Visit.device_type.expression,
}


def _said(key: str) -> ColumnElement[str | None]:
    text = func.left(Event.properties[key].astext, PATH_LENGTH)
    return case((text.regexp_match(DRAWN), text))


def _done() -> ColumnElement[str]:
    """What was done, as "Link: apps.example": by the name the site gave it, or else where it led."""
    return func.concat_ws(
        ": ",
        case(ACTIONS, value=Event.name),
        func.coalesce(_said("label"), _said("link_host"), _said("file")),
    )


_BOUNCED = func.count().filter(Visit.page_views == 1)
_ACTED = func.count().filter(Visit.actions > 0)


def _began(table: type[PageView | Visit], selection: WebSelection) -> Conditions:
    return [
        *([table.received_at >= selection.start] if selection.start else []),
        table.received_at < selection.end,
    ]


def _since(
    table: type[Event | PageView], selection: WebSelection
) -> list[ColumnElement[bool]]:
    """The website's, from the start of the range: what belongs to a visit arrived with it or after."""
    return [
        table.app_id == selection.app_id,
        *([table.received_at >= selection.start] if selection.start else []),
    ]


def _saw(selection: WebSelection, path: str) -> ColumnElement[bool]:
    return Visit.session_id.in_(
        select(PageView.session_id).where(
            *_since(PageView, selection),
            _KEPT,
            PageView.views > 0,
            PageView.path == path,
        )
    )


def _missed(selection: WebSelection, path: str) -> ColumnElement[bool]:
    return Visit.session_id.in_(
        select(PageView.session_id).where(
            *_since(PageView, selection),
            _KEPT,
            PageView.views > 0,
            PageView.path == path,
            PageView.status.in_(MISSING),
        )
    )


def _did(selection: WebSelection, action: str) -> ColumnElement[bool]:
    return Visit.session_id.in_(
        select(Event.session_id).where(
            *_since(Event, selection),
            Event.name.in_(ACTIONS),
            Event.session_id.isnot(None),
            _done() == action,
        )
    )


# The filters that are no column of the visit.
_BY_WHAT_HAPPENED: Mapping[str, Callable[[WebSelection, str], ColumnElement[bool]]] = {
    "saw": _saw,
    "missing": _missed,
    "action": _did,
}
FILTERS = (*_BREAKDOWNS, *_BY_WHAT_HAPPENED)


def _visited(selection: WebSelection) -> Conditions:
    return [
        Visit.app_id == selection.app_id,
        *_began(Visit, selection),
        Visit.page_views > 0,
        *(
            _BY_WHAT_HAPPENED[name](selection, value)
            if name in _BY_WHAT_HAPPENED
            else _BREAKDOWNS[name] == value
            for name, value in selection.filters.items()
        ),
    ]


def _of_visits(selection: WebSelection) -> Conditions:
    """The page views of the selection, those of which only the departure arrived too."""
    if not selection.filters:
        return [PageView.app_id == selection.app_id, *_began(PageView, selection)]
    return [
        *_since(PageView, selection),
        _KEPT,
        PageView.session_id.in_(select(Visit.session_id).where(*_visited(selection))),
    ]


def _viewed(selection: WebSelection) -> Conditions:
    return [*_of_visits(selection), PageView.views > 0]


class WebCRUD:
    async def first_view_at(self, db: AsyncSession, app_id: str) -> datetime | None:
        """When the website's first page view that is still kept began."""
        result = await db.execute(
            select(func.min(PageView.received_at)).where(PageView.app_id == app_id)
        )
        return result.scalar_one()

    async def view_counts(
        self, db: AsyncSession, selection: WebSelection
    ) -> Row[int, int, int]:
        """(page views, those of browsers that keep no id, visitors)."""
        views = func.coalesce(func.sum(PageView.views), 0)
        unkept = func.sum(PageView.views).filter(~PageView.visitor_kept)
        return (
            await db.execute(
                select(
                    cast(views, Integer),
                    cast(func.coalesce(unkept, 0), Integer),
                    func.count(func.distinct(PageView.visitor_id)).filter(_KEPT),
                ).where(*_viewed(selection))
            )
        ).one()

    async def returning_visitors(
        self, db: AsyncSession, selection: WebSelection
    ) -> int:
        """The selection's visitors who by its end had made more than one visit to the website, as
        far back as events are kept."""
        # Two sets of visitors, each made once: a lookup of each visitor's other visits costs the
        # square of what one visitor sends.
        here = (
            select(PageView.visitor_id)
            .where(*_viewed(selection), _KEPT)
            .distinct()
            .subquery("here")
        )
        returned = (
            select(Visit.visitor_id)
            .where(
                Visit.app_id == selection.app_id,
                Visit.received_at < selection.end,
                Visit.page_views > 0,
            )
            .group_by(Visit.visitor_id)
            .having(func.count() > 1)
            .subquery("returned")
        )
        result = await db.execute(
            select(func.count())
            .select_from(here)
            .join(returned, here.c.visitor_id == returned.c.visitor_id)
        )
        return result.scalar_one()

    async def visit_counts(
        self, db: AsyncSession, selection: WebSelection
    ) -> Row[int, int, int, float | None]:
        """(visits, those of a single page view, those that did something, page views per visit)."""
        return (
            await db.execute(
                select(
                    func.count(), _BOUNCED, _ACTED, func.avg(Visit.page_views)
                ).where(*_visited(selection))
            )
        ).one()

    async def visits_by(
        self, db: AsyncSession, selection: WebSelection, limit: int = VALUES_SHOWN
    ) -> dict[str, list[Row[Any]]]:
        """{dimension: its `limit` commonest (value, visits, bounces, acted)}. A visit that lacks one
        is left out of it, but for the referrer: a visit without one is counted as NO_REFERRER."""
        commonest = []
        for name, shown in _BREAKDOWNS.items():
            value = shown.label("value")
            commonest.append(
                select(
                    select(
                        literal(name, Text).label("dimension"),
                        value,
                        func.count().label("visits"),
                        _BOUNCED.label("bounces"),
                        _ACTED.label("acted"),
                    )
                    .where(*_visited(selection), shown.isnot(None))
                    .group_by(value)
                    .order_by(desc("visits"), value)
                    .limit(limit)
                    .subquery()
                )
            )
        found: dict[str, list[Row[Any]]] = {name: [] for name in _BREAKDOWNS}
        rows: Sequence[Row[Any]] = (await db.execute(union_all(*commonest))).all()
        for row in rows:
            found[row.dimension].append(row)
        # A union keeps no order of its own.
        return {
            name: sorted(values, key=lambda v: (-v.visits, v.value))
            for name, values in found.items()
        }

    async def visits_by_action(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[Any]]:
        """(value, visits, bounces, acted) of the VALUES_SHOWN commonest things done; a visit that
        did one twice counts once."""
        done = (
            select(Event.session_id, _done().label("value"))
            .where(
                *_since(Event, selection),
                Event.name.in_(ACTIONS),
                Event.session_id.isnot(None),
            )
            .distinct()
            .subquery("done")
        )
        return await self._visits_of(db, selection, done)

    async def visits_by_missing_page(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[Any]]:
        """The same, by the pages asked for that are not there."""
        missed = (
            select(PageView.session_id, PageView.path.label("value"))
            .where(
                *_since(PageView, selection),
                _KEPT,
                PageView.views > 0,
                PageView.status.in_(MISSING),
            )
            .distinct()
            .subquery("missed")
        )
        return await self._visits_of(db, selection, missed)

    async def _visits_of(
        self, db: AsyncSession, selection: WebSelection, values: Subquery
    ) -> list[Row[Any]]:
        result = await db.execute(
            select(
                values.c.value,
                func.count().label("visits"),
                _BOUNCED.label("bounces"),
                _ACTED.label("acted"),
            )
            .select_from(Visit)
            .join(values, Visit.session_id == values.c.session_id)
            .where(*_visited(selection))
            .group_by(values.c.value)
            .order_by(desc("visits"), values.c.value)
            .limit(VALUES_SHOWN)
        )
        return list(result.all())

    async def timeline(
        self, db: AsyncSession, selection: WebSelection, bucket_key: str
    ) -> list[tuple[datetime, int]]:
        """(bucket start, page views) per bucket that has any, oldest first."""
        bucket = bucket_of(bucket_key, PageView.received_at).label("bucket")
        result = await db.execute(
            select(bucket, cast(func.sum(PageView.views), Integer).label("views"))
            .where(*_viewed(selection))
            .group_by(bucket)
            .order_by(bucket)
        )
        return [(row.bucket, row.views) for row in result.all()]

    async def visits(
        self, db: AsyncSession, selection: WebSelection, *, skip: int, limit: int
    ) -> tuple[list[Visit], int]:
        """The selection's visits, the latest begun first, and how many there are."""
        chosen = _visited(selection)
        total = await db.execute(select(func.count()).select_from(Visit).where(*chosen))
        result = await db.execute(
            select(Visit)
            .where(*chosen)
            .order_by(Visit.received_at.desc(), Visit.session_id)
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all()), total.scalar_one()

    async def visit(
        self, db: AsyncSession, app_id: str, session_id: str
    ) -> Visit | None:
        result = await db.execute(
            select(Visit).where(
                Visit.app_id == app_id,
                Visit.session_id == session_id,
                Visit.page_views > 0,
            )
        )
        return result.scalar_one_or_none()

    async def visit_pages(
        self, db: AsyncSession, app_id: str, session_id: str
    ) -> list[PageView]:
        """The first STEPS_SHOWN page views of a visit, in order."""
        result = await db.execute(
            select(PageView)
            .where(
                PageView.app_id == app_id,
                PageView.session_id == session_id,
                _KEPT,
                PageView.views > 0,
            )
            .order_by(PageView.viewed_at, PageView.first_event_id)
            .limit(STEPS_SHOWN)
        )
        return list(result.scalars().all())

    async def visit_actions(
        self, db: AsyncSession, app_id: str, session_id: str
    ) -> list[Row[datetime, str]]:
        """(when, what) of the first STEPS_SHOWN things done in a visit, in order."""
        result = await db.execute(
            select(Event.timestamp, _done().label("done"))
            .where(
                Event.app_id == app_id,
                Event.session_id == session_id,
                Event.name.in_(ACTIONS),
            )
            .order_by(Event.timestamp, Event.id)
            .limit(STEPS_SHOWN)
        )
        return list(result.all())

    async def website_visits(
        self,
        db: AsyncSession,
        app_ids: Collection[str],
        start: datetime | None,
        end: datetime,
    ) -> list[Row[Any]]:
        """(app_id, visits, bounces, acted, visitors) of each website that had a visit."""
        result = await db.execute(
            select(
                Visit.app_id,
                func.count().label("visits"),
                _BOUNCED.label("bounces"),
                _ACTED.label("acted"),
                func.count(func.distinct(Visit.visitor_id)).label("visitors"),
            )
            .where(
                Visit.app_id.in_(app_ids),
                *([Visit.received_at >= start] if start else []),
                Visit.received_at < end,
                Visit.page_views > 0,
            )
            .group_by(Visit.app_id)
        )
        rows: Sequence[Row[Any]] = result.all()
        return list(rows)

    async def pages(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[str, int, int]]:
        """(path, page views, visitors) of the PAGES_SHOWN most viewed pages."""
        result = await db.execute(
            select(
                PageView.path,
                cast(func.sum(PageView.views), Integer).label("views"),
                func.count(func.distinct(PageView.visitor_id))
                .filter(_KEPT)
                .label("visitors"),
            )
            .where(*_viewed(selection))
            .group_by(PageView.path)
            .order_by(desc("views"), PageView.path)
            .limit(PAGES_SHOWN)
        )
        return list(result.all())

    async def transitions(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[tuple[str, str, int]]:
        """(page, next page, times) of the TRANSITIONS_SHOWN commonest moves inside a visit."""
        moves = (
            select(
                PageView.path.label("next_page"),
                func.lag(PageView.path)
                .over(
                    partition_by=PageView.session_id,
                    order_by=(PageView.viewed_at, PageView.first_event_id),
                )
                .label("page"),
            )
            .where(*_viewed(selection), _KEPT)
            .subquery("moves")
        )
        result = await db.execute(
            select(moves.c.page, moves.c.next_page, func.count().label("times"))
            .where(moves.c.page != moves.c.next_page)
            .group_by(moves.c.page, moves.c.next_page)
            .order_by(desc("times"), moves.c.page, moves.c.next_page)
            .limit(TRANSITIONS_SHOWN)
        )
        return [(row.page, row.next_page, row.times) for row in result.all()]

    async def time_on_page(
        self,
        db: AsyncSession,
        selection: WebSelection,
        paths: Sequence[str] | None = None,
    ) -> list[Row[str | None, int, float, float, float]]:
        """(path, page views measured, average, median and longest visible ms) of `paths`, or one row
        with no path over the whole site."""
        path = PageView.path if paths is not None else literal(None, Text)
        seen = PageView.visible_ms
        query = (
            select(
                path.label("path"),
                func.count().label("views"),
                func.avg(seen).label("average"),
                func.percentile_cont(0.5).within_group(seen).label("median"),
                func.max(seen).label("longest"),
            )
            .where(*_of_visits(selection), seen.isnot(None))
            .having(func.count() > 0)
        )
        if paths is not None:
            query = query.where(PageView.path.in_(paths)).group_by(PageView.path)
        return list((await db.execute(query)).all())

    async def page_timings(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[Any]]:
        """(whole_site, path, loads, each of TIMINGS at its 75th percentile): the whole site first,
        then the PAGES_SHOWN pages loaded most."""
        whole_site = func.grouping(PageView.path)
        query = (
            select(
                (whole_site == 1).label("whole_site"),
                PageView.path,
                func.count().label("loads"),
                *(
                    func.percentile_cont(0.75).within_group(timing).label(key)
                    for key, timing in TIMINGS.items()
                ),
            )
            .where(
                *_of_visits(selection),
                func.coalesce(*TIMINGS.values()).isnot(None),
            )
            .group_by(func.rollup(PageView.path))
            .having(func.count() > 0)
            .order_by(desc("whole_site"), desc("loads"), PageView.path)
            .limit(PAGES_SHOWN + 1)
        )
        return list((await db.execute(query)).all())


web_crud = WebCRUD()
