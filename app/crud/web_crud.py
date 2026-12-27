"""Website queries: visitors, visits, pages and page timing, from `visits` and `page_views`, which
visit_crud makes from the events the beacon sends.

A visit is a `session_id`, a visitor a `device_id`. A browser that keeps no ids (VISITOR_NOT_KEPT) has
new ones on every page, so its page views are counted as views and make no visitor and no visit. Visits
and page views are in a time range by when they began."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Integer,
    Row,
    SQLColumnExpression,
    Text,
    and_,
    case,
    cast,
    desc,
    func,
    literal,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.visible_text import DRAWN
from app.crud._event_predicates import (
    PATH_LENGTH,
    VIEWED,
    Conditions,
    time_conditions,
)
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit

PAGES_SHOWN = 50
VALUES_SHOWN = 10
TRANSITIONS_SHOWN = 50
NO_REFERRER = "Direct or unknown"

# What each `leave` reports of its page load: milliseconds, but for the layout shift score.
TIMINGS = {
    "load_ms": PageView.load_ms,
    "ttfb_ms": PageView.ttfb_ms,
    "lcp_ms": PageView.lcp_ms,
    "inp_ms": PageView.inp_ms,
    "cls": PageView.cls,
}


def page_views(app_id: str, hours: int) -> Conditions:
    """The events every figure counts as a page view, for a query over events."""
    path = func.left(Event.properties["screen"].astext, PATH_LENGTH)
    return [*time_conditions(hours, app_id, VIEWED), path.regexp_match(DRAWN)]


def _in_range(table: type[PageView | Visit], hours: int) -> ColumnElement[bool]:
    if hours <= 0:
        return true()
    return table.received_at >= datetime.now(UTC) - timedelta(hours=hours)


def _viewed(app_id: str, hours: int) -> Conditions:
    return [PageView.app_id == app_id, _in_range(PageView, hours), PageView.views > 0]


def _visited(app_id: str, hours: int) -> Conditions:
    return [Visit.app_id == app_id, _in_range(Visit, hours), Visit.page_views > 0]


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


class WebCRUD:
    async def view_counts(
        self, db: AsyncSession, app_id: str, hours: int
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
                ).where(*_viewed(app_id, hours))
            )
        ).one()

    async def returning_visitors(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> int:
        """The range's visitors who made more than one visit, in the range or before it, as far
        back as events are kept."""
        # Two sets of visitors, each made once: a lookup of each visitor's other visits costs the
        # square of what one visitor sends.
        here = (
            select(PageView.visitor_id)
            .where(*_viewed(app_id, hours), _KEPT)
            .distinct()
            .subquery("here")
        )
        returned = (
            select(Visit.visitor_id)
            .where(*_visited(app_id, hours=0))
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
        self, db: AsyncSession, app_id: str, hours: int
    ) -> Row[int, int, float | None]:
        """(visits, those of a single page view, page views per visit)."""
        return (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(Visit.page_views == 1),
                    func.avg(Visit.page_views),
                ).where(*_visited(app_id, hours))
            )
        ).one()

    async def visits_by(
        self, db: AsyncSession, app_id: str, hours: int, limit: int = VALUES_SHOWN
    ) -> dict[str, list[tuple[str, int]]]:
        """{dimension: its `limit` commonest (value, visits)}. A visit that lacks one is left out of
        it, but for the referrer: a visit without one is counted as NO_REFERRER."""
        commonest = []
        for name, shown in _BREAKDOWNS.items():
            value = shown.label("value")
            commonest.append(
                select(
                    select(
                        literal(name, Text).label("dimension"),
                        value,
                        func.count().label("visits"),
                    )
                    .where(*_visited(app_id, hours), shown.isnot(None))
                    .group_by(value)
                    .order_by(desc("visits"), value)
                    .limit(limit)
                    .subquery()
                )
            )
        found: dict[str, list[tuple[str, int]]] = {name: [] for name in _BREAKDOWNS}
        rows: Sequence[Row[Any]] = (await db.execute(union_all(*commonest))).all()
        for row in rows:
            found[row.dimension].append((row.value, row.visits))
        # A union keeps no order of its own.
        return {
            name: sorted(values, key=lambda v: (-v[1], v[0]))
            for name, values in found.items()
        }

    async def pages(
        self, db: AsyncSession, app_id: str, hours: int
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
            .where(*_viewed(app_id, hours))
            .group_by(PageView.path)
            .order_by(desc("views"), PageView.path)
            .limit(PAGES_SHOWN)
        )
        return list(result.all())

    async def transitions(
        self, db: AsyncSession, app_id: str, hours: int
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
            .where(*_viewed(app_id, hours), _KEPT)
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
        app_id: str,
        hours: int,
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
            .where(
                PageView.app_id == app_id, _in_range(PageView, hours), seen.isnot(None)
            )
            .having(func.count() > 0)
        )
        if paths is not None:
            query = query.where(PageView.path.in_(paths)).group_by(PageView.path)
        return list((await db.execute(query)).all())

    async def page_timings(
        self, db: AsyncSession, app_id: str, hours: int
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
                PageView.app_id == app_id,
                _in_range(PageView, hours),
                func.coalesce(*TIMINGS.values()).isnot(None),
            )
            .group_by(func.rollup(PageView.path))
            .having(func.count() > 0)
            .order_by(desc("whole_site"), desc("loads"), PageView.path)
            .limit(PAGES_SHOWN + 1)
        )
        return list((await db.execute(query)).all())


web_crud = WebCRUD()
