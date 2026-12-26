"""Website queries: visitors, visits, pages and page timing, from the events the beacon sends.

A visit is a `session_id`, a visitor a `device_id`. A browser that keeps no ids (VISITOR_NOT_KEPT) has
new ones on every page, so its page views are counted as views and make no visitor and no visit."""

from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import (
    CTE,
    ColumnElement,
    Integer,
    Row,
    Text,
    and_,
    case,
    cast,
    column,
    desc,
    func,
    literal,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import VISITOR_NOT_KEPT
from app.core.visible_text import DRAWN, DRAWN_TEXT
from app.crud._event_predicates import Conditions, property_number, time_conditions
from app.models.event_model import Event

# Anyone can store long paths, and a holder of the app's DSN long labels. They compress to almost nothing
# in the table, and a sort writes them to disk whole for every visit. Every figure cuts them alike, so
# pages that differ only later on are counted as one.
PATH_LENGTH = 500
LABEL_LENGTH = 200
PAGES_SHOWN = 50
VALUES_SHOWN = 10
TRANSITIONS_SHOWN = 50
NO_REFERRER = "Direct or unknown"

# What each `leave` reports of its page load: milliseconds, but for the layout shift score.
TIMINGS = ("load_ms", "ttfb_ms", "lcp_ms", "inp_ms", "cls")


def _property(key: str) -> ColumnElement[str]:
    value: ColumnElement[str] = Event.properties[key].astext
    return value


def _path() -> ColumnElement[str]:
    return func.left(_property("screen"), PATH_LENGTH)


def _drawn(value: ColumnElement[Any]) -> ColumnElement[str | None]:
    """The value without the characters at its ends that draw nothing; NULL when no other is left."""
    return func.substring(value, DRAWN_TEXT)


def _label(value: ColumnElement[Any]) -> ColumnElement[str | None]:
    """A value to count visits by, of at most LABEL_LENGTH characters."""
    return _drawn(func.left(_drawn(value), LABEL_LENGTH))


def _on_a_page(app_id: str, hours: int, name: str) -> Conditions:
    """The window's events of one name that say which page they are about."""
    return [*time_conditions(hours, app_id, name), _path().regexp_match(DRAWN)]


def page_views(app_id: str, hours: int) -> Conditions:
    """What every figure counts as a page view."""
    return _on_a_page(app_id, hours, "screen_viewed")


def _kept() -> Conditions:
    """Events of a browser that keeps its ids: the page views that make visitors and visits."""
    return [
        _property(VISITOR_NOT_KEPT).is_(None),
        Event.session_id != "",
        Event.device_id != "",
    ]


def _page_view_id() -> ColumnElement[str]:
    """What ties the events of one page view together; an event without one stands alone. Hashed,
    since a holder of the app's DSN chooses its length."""
    return func.coalesce(
        func.md5(func.nullif(_property("view_id"), "")), cast(Event.id, Text)
    )


# What of a visit's first page view the breakdowns count, beside its page and device type.
_ARRIVAL = (
    "referrer_host",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "country",
    "region",
    "city",
    "browser",
    "os",
)


def _visits(app_id: str, hours: int) -> CTE:
    """One row per visit: how it arrived (its first page view), its last page and its page views.
    Labels are as sent, cut to twice what is shown: visits_by trims each different one once."""
    # Read once per event: each `->>` would unpack all of an event's properties again.
    sent = (
        func.jsonb_to_record(
            case(
                (
                    func.jsonb_typeof(Event.properties) == "object",
                    Event.properties,
                ),
                else_=func.jsonb_build_object(),
            )
        )
        .table_valued(
            *(column(key, Text) for key in ("screen", VISITOR_NOT_KEPT, *_ARRIVAL)),
            name="sent",
        )
        .render_derived(with_types=True)
    )
    path = func.left(sent.c.screen, PATH_LENGTH)
    views = (
        select(
            Event.session_id,
            Event.timestamp,
            Event.received_at,
            Event.id,
            path.label("path"),
            *(func.left(sent.c[key], 2 * LABEL_LENGTH).label(key) for key in _ARRIVAL),
            func.left(Event.device_type, 2 * LABEL_LENGTH).label("device_type"),
        )
        .select_from(Event)
        .join(sent, true())
        .where(
            *time_conditions(hours, app_id, "screen_viewed"),
            Event.session_id != "",
            Event.device_id != "",
            path.regexp_match(DRAWN),
            sent.c[VISITOR_NOT_KEPT].is_(None),
        )
        # Kept apart, or the planner sorts the values as sent and cuts them afterwards.
        .offset(0)
        .subquery("views")
    )
    in_order = (views.c.timestamp, views.c.received_at, views.c.id)
    ranked = (
        select(
            views.c.path.label("entry"),
            func.last_value(views.c.path)
            .over(
                partition_by=views.c.session_id,
                order_by=in_order,
                range_=(None, None),
            )
            .label("exit"),
            func.count().over(partition_by=views.c.session_id).label("views"),
            func.row_number()
            .over(partition_by=views.c.session_id, order_by=in_order)
            .label("nth"),
            *(views.c[key] for key in (*_ARRIVAL, "device_type")),
        )
    ).subquery("ranked")
    return select(ranked).where(ranked.c.nth == 1).cte("visits")


def _joined(separator: str, *values: ColumnElement[Any]) -> ColumnElement[str | None]:
    return func.nullif(func.concat_ws(separator, *map(_label, values)), "")


# The breakdowns: the visit's columns each one counts, and the value it shows for them. NULL is no
# value, and leaves the visit out.
_BREAKDOWNS: dict[
    str, tuple[tuple[str, ...], Callable[..., ColumnElement[str | None]]]
] = {
    "entry": (("entry",), lambda path: path),
    "exit": (("exit",), lambda path: path),
    "referrer": (
        ("referrer_host",),
        lambda host: func.coalesce(_label(host), NO_REFERRER),
    ),
    "campaign": (
        ("utm_source", "utm_medium", "utm_campaign"),
        lambda *tags: _joined(" / ", *tags),
    ),
    "country": (("country",), _label),
    "city": (
        ("city", "region", "country"),
        lambda city, *rest: case(
            (_label(city).isnot(None), _joined(", ", city, *rest))
        ),
    ),
    "browser": (("browser",), _label),
    "os": (("os",), _label),
    "device_type": (("device_type",), _label),
}


class WebCRUD:
    async def view_counts(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> Row[int, int, int]:
        """(page views, those of browsers that keep no id, visitors)."""
        kept = _property(VISITOR_NOT_KEPT).is_(None)
        return (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(~kept),
                    func.count(func.distinct(Event.device_id)).filter(*_kept()),
                ).where(*page_views(app_id, hours))
            )
        ).one()

    async def returning_visitors(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> int:
        """The window's visitors who made more than one visit, in the window or before it, as far
        back as events are kept."""
        # One pass over every page view held, with no join: a lookup of each visitor's other events
        # costs the square of what one visitor sends.
        returned = (
            select(Event.device_id)
            .where(*page_views(app_id, hours=0), *_kept())
            .group_by(Event.device_id)
            .having(
                and_(
                    func.min(Event.session_id) != func.max(Event.session_id),
                    *(func.bool_or(inside) for inside in time_conditions(hours)),
                )
            )
            .subquery("returned")
        )
        result = await db.execute(select(func.count()).select_from(returned))
        return result.scalar_one()

    async def visit_counts(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> Row[int, int, float | None]:
        """(visits, those of a single page view, page views per visit)."""
        visits = _visits(app_id, hours)
        return (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(visits.c.views == 1),
                    func.avg(visits.c.views),
                ).select_from(visits)
            )
        ).one()

    async def visits_by(
        self, db: AsyncSession, app_id: str, hours: int, limit: int = VALUES_SHOWN
    ) -> dict[str, list[tuple[str, int]]]:
        """{dimension: its `limit` commonest (value, visits)}. A visit that lacks one is left out of
        it, but for the referrer: a visit without one is counted as NO_REFERRER."""
        visits = _visits(app_id, hours)
        commonest = []
        for name, (keys, shown) in _BREAKDOWNS.items():
            columns = [visits.c[key] for key in keys]
            alike = (
                select(*columns, func.count().label("visits"))
                .group_by(*columns)
                # Kept apart, or the planner trims every visit's labels to filter before it groups.
                .offset(0)
                .subquery()
            )
            values = (
                select(
                    shown(*(alike.c[key] for key in keys)).label("value"),
                    alike.c.visits,
                )
            ).subquery()
            commonest.append(
                select(
                    select(
                        literal(name, Text).label("dimension"),
                        values.c.value,
                        cast(func.sum(values.c.visits), Integer).label("visits"),
                    )
                    .where(values.c.value.isnot(None))
                    .group_by(values.c.value)
                    .order_by(desc("visits"), values.c.value)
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
        screen = _path()
        result = await db.execute(
            select(
                screen.label("path"),
                func.count().label("views"),
                func.count(func.distinct(Event.device_id))
                .filter(*_kept())
                .label("visitors"),
            )
            .where(*page_views(app_id, hours))
            .group_by(screen)
            .order_by(desc("views"), screen)
            .limit(PAGES_SHOWN)
        )
        return list(result.all())

    async def transitions(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> list[tuple[str, str, int]]:
        """(page, next page, times) of the TRANSITIONS_SHOWN commonest moves inside a visit."""
        path = _path()
        moves = (
            select(
                path.label("next_page"),
                func.lag(path)
                .over(
                    partition_by=Event.session_id,
                    order_by=(Event.timestamp, Event.received_at, Event.id),
                )
                .label("page"),
            )
            .where(*page_views(app_id, hours), *_kept())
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
        with no path over the whole site. A page hidden more than once reports each stretch: a page
        view's time is their sum."""
        screen = _path()
        seen = (
            select(
                screen.label("path"),
                func.sum(property_number("visible_ms")).label("ms"),
            )
            .where(
                *_on_a_page(app_id, hours, "page_left"),
                *([screen.in_(paths)] if paths is not None else []),
            )
            .group_by(screen, _page_view_id())
            .subquery("seen")
        )
        path = seen.c.path if paths is not None else literal(None, Text)
        query = (
            select(
                path.label("path"),
                func.count().label("views"),
                func.avg(seen.c.ms).label("average"),
                func.percentile_cont(0.5).within_group(seen.c.ms).label("median"),
                func.max(seen.c.ms).label("longest"),
            )
            .where(seen.c.ms.isnot(None))
            .having(func.count() > 0)
        )
        if paths is not None:
            query = query.group_by(seen.c.path)
        return list((await db.execute(query)).all())

    async def page_timings(
        self, db: AsyncSession, app_id: str, hours: int
    ) -> list[Row[Any]]:
        """(whole_site, path, loads, each of TIMINGS at its 75th percentile): the whole site first,
        then the PAGES_SHOWN pages loaded most. Every `leave` of a page view repeats its latest
        timings, which only grow, so a load's is the largest."""
        screen = _path()
        loads = (
            select(
                screen.label("path"),
                *(func.max(property_number(key)).label(key) for key in TIMINGS),
            )
            .where(
                *_on_a_page(app_id, hours, "page_left"),
                func.coalesce(*(property_number(key) for key in TIMINGS)).isnot(None),
            )
            .group_by(screen, _page_view_id())
            .subquery("loads")
        )
        whole_site = func.grouping(loads.c.path)
        query = (
            select(
                (whole_site == 1).label("whole_site"),
                loads.c.path,
                func.count().label("loads"),
                *(
                    func.percentile_cont(0.75).within_group(loads.c[key]).label(key)
                    for key in TIMINGS
                ),
            )
            .group_by(func.rollup(loads.c.path))
            .having(func.count() > 0)
            .order_by(desc("whole_site"), desc("loads"), loads.c.path)
            .limit(PAGES_SHOWN + 1)
        )
        return list((await db.execute(query)).all())


web_crud = WebCRUD()
