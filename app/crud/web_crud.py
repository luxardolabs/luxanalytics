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
    CompoundSelect,
    DateTime,
    Integer,
    Result,
    Row,
    Select,
    SQLColumnExpression,
    String,
    Text,
    and_,
    any_,
    case,
    cast,
    column,
    desc,
    func,
    literal,
    null,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.base import ReadOnlyColumnCollection

from app.core.constants import SCREEN_SHOWN, VISITOR_NOT_KEPT
from app.crud._event_predicates import (
    ACTION_NAMES,
    ACTIONS,
    PATH_LENGTH,
    Conditions,
    action_done,
    bucket_of,
    number_or_null,
)
from app.crud._planning import never_row_by_row
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.schemas.web_analytics_schema import NO_REFERRER, WebSelection

PAGES_SHOWN = 50
VALUES_SHOWN = 10
TRANSITIONS_SHOWN = 50
# One visit's pages and actions: a sender can make them without end.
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


Columns = ReadOnlyColumnCollection[str, Any]


def _breakdowns(visit: Columns) -> dict[str, ColumnElement[Any]]:
    """What each breakdown shows for a visit. NULL is no value, and leaves the visit out."""
    return {
        "entry": visit.entry,
        "exit": visit.exit,
        "referrer": func.coalesce(visit.referrer_host, NO_REFERRER),
        "campaign": _joined(
            " / ", visit.utm_source, visit.utm_medium, visit.utm_campaign
        ),
        "country": visit.country,
        "city": case(
            (
                visit.city.isnot(None),
                _joined(", ", visit.city, visit.region, visit.country),
            )
        ),
        "browser": visit.browser,
        "os": visit.os,
        "device_type": visit.device_type,
    }


_VISIT = Visit.__table__.c
_BREAKDOWNS = _breakdowns(_VISIT)
# What _breakdowns, _bounced and _acted read.
_BROKEN_DOWN = (
    "entry",
    "exit",
    "referrer_host",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "country",
    "region",
    "city",
    "browser",
    "os",
    "device_type",
    "page_views",
    "actions",
)


def _bounced(visit: Columns = _VISIT) -> ColumnElement[int]:
    return func.count().filter(visit.page_views == 1)


def _acted(visit: Columns = _VISIT) -> ColumnElement[int]:
    return func.count().filter(visit.actions > 0)


def _began(table: type[PageView | Visit], selection: WebSelection) -> Conditions:
    return [
        *([table.received_at >= selection.start] if selection.start else []),
        table.received_at < selection.end,
    ]


def _since(selection: WebSelection) -> Conditions:
    """The website's page views from the start of the range: a visit's arrived with it or after."""
    return [
        PageView.app_id == selection.app_id,
        *([PageView.received_at >= selection.start] if selection.start else []),
    ]


def _read_once(column: SQLColumnExpression[Any]) -> ColumnElement[Any]:
    """The text itself, in place of a reference to it. A long one is stored apart from its row, and a
    sort or a grouping would fetch it again at each comparison. For the columns of a subquery kept
    whole (`offset(0)`, or a CTE read more than once)."""
    return column.concat("")


def _saw(selection: WebSelection, path: str) -> ColumnElement[bool]:
    return Visit.session_id.in_(
        select(PageView.session_id).where(
            *_since(selection),
            _KEPT,
            PageView.views > 0,
            PageView.path == path,
        )
    )


def _missed(selection: WebSelection, path: str) -> ColumnElement[bool]:
    return Visit.session_id.in_(
        select(PageView.session_id).where(
            *_since(selection),
            _KEPT,
            PageView.views > 0,
            PageView.path == path,
            PageView.status.in_(MISSING),
        )
    )


def _did(_selection: WebSelection, action: str) -> ColumnElement[bool]:
    return literal(action) == any_(Visit.did)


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
        *_since(selection),
        _KEPT,
        PageView.session_id.in_(select(Visit.session_id).where(*_visited(selection))),
    ]


def _viewed(selection: WebSelection) -> Conditions:
    return [*_of_visits(selection), PageView.views > 0]


async def _read[*Read](
    db: AsyncSession, query: Select[*Read] | CompoundSelect[*Read]
) -> Result[*Read]:
    await never_row_by_row(db)
    return await db.execute(query)


class WebCRUD:
    async def first_view_at(self, db: AsyncSession, app_id: str) -> datetime | None:
        """When the website's first page view that is still kept began."""
        result = await _read(
            db, select(func.min(PageView.received_at)).where(PageView.app_id == app_id)
        )
        return result.scalar_one()

    async def view_counts(
        self, db: AsyncSession, selection: WebSelection
    ) -> Row[int, int, int]:
        """(page views, those of browsers that keep no id, visitors)."""
        views = func.coalesce(func.sum(PageView.views), 0)
        unkept = func.sum(PageView.views).filter(~PageView.visitor_kept)
        return (
            await _read(
                db,
                select(
                    cast(views, Integer),
                    cast(func.coalesce(unkept, 0), Integer),
                    func.count(func.distinct(PageView.visitor_id)).filter(_KEPT),
                ).where(*_viewed(selection)),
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
        result = await _read(
            db,
            select(func.count())
            .select_from(here)
            .join(returned, here.c.visitor_id == returned.c.visitor_id),
        )
        return result.scalar_one()

    async def visit_counts(
        self, db: AsyncSession, selection: WebSelection
    ) -> Row[int, int, int, float | None]:
        """(visits, those of a single page view, those that did something, page views per visit)."""
        return (
            await _read(
                db,
                select(
                    func.count(), _bounced(), _acted(), func.avg(Visit.page_views)
                ).where(*_visited(selection)),
            )
        ).one()

    async def visits_by(
        self, db: AsyncSession, selection: WebSelection, limit: int = VALUES_SHOWN
    ) -> dict[str, list[Row[Any]]]:
        """{dimension: its `limit` commonest (value, visits, bounces, acted)}. A visit that lacks one
        is left out of it, but for the referrer: a visit without one is counted as NO_REFERRER."""
        # Read once, however many filters pick them.
        visit = (
            select(
                *(
                    _read_once(_VISIT[name]).label(name)
                    if isinstance(_VISIT[name].type, String)
                    else _VISIT[name]
                    for name in _BROKEN_DOWN
                )
            )
            .where(*_visited(selection))
            .cte("chosen")
            .c
        )
        commonest = []
        for name, shown in _breakdowns(visit).items():
            value = shown.label("value")
            commonest.append(
                select(
                    select(
                        literal(name, Text).label("dimension"),
                        value,
                        func.count().label("visits"),
                        _bounced(visit).label("bounces"),
                        _acted(visit).label("acted"),
                    )
                    .where(shown.isnot(None))
                    .group_by(value)
                    .order_by(desc("visits"), value)
                    .limit(limit)
                    .subquery()
                )
            )
        found: dict[str, list[Row[Any]]] = {name: [] for name in _BREAKDOWNS}
        rows: Sequence[Row[Any]] = (await _read(db, union_all(*commonest))).all()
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
        names = (
            func.unnest(Visit.did)
            .table_valued(column("value", Text), name="names")
            .render_derived()
        )
        value = names.c.value
        result = await _read(
            db,
            select(
                value,
                func.count().label("visits"),
                _bounced().label("bounces"),
                _acted().label("acted"),
            )
            .select_from(Visit)
            .join(names, true())
            .where(*_visited(selection))
            .group_by(value)
            .order_by(desc("visits"), value)
            .limit(VALUES_SHOWN),
        )
        return list(result.all())

    async def visits_by_missing_page(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[Any]]:
        """The same, by the pages asked for that are not there."""
        asked = (
            select(PageView.session_id, _read_once(PageView.path).label("value"))
            .where(
                *_since(selection),
                _KEPT,
                PageView.views > 0,
                PageView.status.in_(MISSING),
            )
            .offset(0)
            .subquery("asked")
        )
        missed = select(asked).distinct().subquery("missed")
        result = await _read(
            db,
            select(
                missed.c.value,
                func.count().label("visits"),
                _bounced().label("bounces"),
                _acted().label("acted"),
            )
            .select_from(Visit)
            .join(missed, Visit.session_id == missed.c.session_id)
            .where(*_visited(selection))
            .group_by(missed.c.value)
            .order_by(desc("visits"), missed.c.value)
            .limit(VALUES_SHOWN),
        )
        return list(result.all())

    async def first_plotted_at(
        self, db: AsyncSession, selection: WebSelection
    ) -> datetime | None:
        """The first moment `timeline` counts a page view at."""
        moment, _, chosen = self._plotted(selection)
        result = await _read(db, select(func.min(moment)).where(*chosen))
        return result.scalar_one()

    async def timeline(
        self, db: AsyncSession, selection: WebSelection, bucket_key: str
    ) -> list[tuple[datetime, int]]:
        """(bucket start, page views) per bucket that has any, oldest first."""
        moment, views, chosen = self._plotted(selection)
        bucket = bucket_of(bucket_key, moment).label("bucket")
        result = await _read(
            db,
            select(bucket, cast(func.sum(views), Integer).label("views"))
            .where(*chosen)
            .group_by(bucket)
            .order_by(bucket),
        )
        return [(row.bucket, row.views) for row in result.all()]

    @staticmethod
    def _plotted(
        selection: WebSelection,
    ) -> tuple[SQLColumnExpression[datetime], SQLColumnExpression[int], Conditions]:
        """(when, how many page views, of which rows). A filtered visit's are all at its beginning, the
        moment it is picked by: the days of a point then hold the visits the point counts."""
        if selection.filters:
            return Visit.received_at, Visit.page_views, _visited(selection)
        return PageView.received_at, PageView.views, _viewed(selection)

    async def visits(
        self, db: AsyncSession, selection: WebSelection, *, skip: int, limit: int
    ) -> tuple[list[Visit], int]:
        """The selection's visits, the latest begun first, and how many there are."""
        chosen = _visited(selection)
        total = await _read(db, select(func.count()).select_from(Visit).where(*chosen))
        result = await _read(
            db,
            select(Visit)
            .where(*chosen)
            .order_by(Visit.received_at.desc(), Visit.session_id)
            .offset(skip)
            .limit(limit),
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
        """The first page views of a visit, one more than STEPS_SHOWN, in order."""
        result = await db.execute(
            select(PageView)
            .where(
                PageView.app_id == app_id,
                PageView.session_id == session_id,
                _KEPT,
                PageView.views > 0,
            )
            .order_by(PageView.viewed_at, PageView.first_event_id)
            .limit(STEPS_SHOWN + 1)
        )
        return list(result.scalars().all())

    async def visit_actions(
        self, db: AsyncSession, app_id: str, session_id: str
    ) -> list[Row[datetime, str]]:
        """(when, what) of the first things done in a visit, one more than STEPS_SHOWN, in order."""
        result = await db.execute(
            select(
                Event.timestamp,
                action_done(*(Event.properties[k].astext for k in ACTION_NAMES)).label(
                    "done"
                ),
            )
            .where(
                Event.app_id == app_id,
                Event.session_id == session_id,
                Event.name.in_(tuple(ACTIONS)),
                Event.properties[VISITOR_NOT_KEPT].astext.is_(None),
                func.nullif(Event.device_id, "").isnot(None),
            )
            .order_by(Event.timestamp, Event.id)
            .limit(STEPS_SHOWN + 1)
        )
        return list(result.all())

    async def website_visits(
        self,
        db: AsyncSession,
        app_ids: Collection[str],
        start: datetime | None,
        end: datetime,
    ) -> list[Row[str, int, int, int, int]]:
        """(app_id, visits, bounces, acted, visitors) of each website that had a visit."""
        result = await _read(
            db,
            select(
                Visit.app_id,
                func.count().label("visits"),
                _bounced().label("bounces"),
                _acted().label("acted"),
                func.count(func.distinct(Visit.visitor_id)).label("visitors"),
            )
            .where(
                Visit.app_id.in_(app_ids),
                *([Visit.received_at >= start] if start else []),
                Visit.received_at < end,
                Visit.page_views > 0,
            )
            .group_by(Visit.app_id),
        )
        return list(result.all())

    async def pages(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[str, int, int]]:
        """(path, page views, visitors) of the PAGES_SHOWN most viewed pages."""
        viewed = (
            select(
                _read_once(PageView.path).label("path"),
                PageView.views,
                case((_KEPT, PageView.visitor_id)).label("visitor"),
            )
            .where(*_viewed(selection))
            .offset(0)
            .subquery("viewed")
        )
        result = await _read(
            db,
            select(
                viewed.c.path,
                cast(func.sum(viewed.c.views), Integer).label("views"),
                func.count(func.distinct(viewed.c.visitor)).label("visitors"),
            )
            .group_by(viewed.c.path)
            .order_by(desc("views"), viewed.c.path)
            .limit(PAGES_SHOWN),
        )
        return list(result.all())

    async def transitions(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[tuple[str, str, int]]:
        """(page, next page, times) of the TRANSITIONS_SHOWN commonest moves inside a visit."""
        viewed = (
            select(
                _read_once(PageView.path).label("path"),
                PageView.session_id,
                PageView.viewed_at,
                PageView.first_event_id,
            )
            .where(*_viewed(selection), _KEPT)
            .offset(0)
            .subquery("viewed")
        )
        moves = select(
            viewed.c.path.label("next_page"),
            func.lag(viewed.c.path)
            .over(
                partition_by=viewed.c.session_id,
                order_by=(viewed.c.viewed_at, viewed.c.first_event_id),
            )
            .label("page"),
        ).subquery("moves")
        result = await _read(
            db,
            select(moves.c.page, moves.c.next_page, func.count().label("times"))
            .where(moves.c.page != moves.c.next_page)
            .group_by(moves.c.page, moves.c.next_page)
            .order_by(desc("times"), moves.c.page, moves.c.next_page)
            .limit(TRANSITIONS_SHOWN),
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
        return list((await _read(db, query)).all())

    async def page_timings(
        self, db: AsyncSession, selection: WebSelection
    ) -> list[Row[Any]]:
        """(whole_site, path, loads, each of TIMINGS at its 75th percentile): the whole site first,
        then the PAGES_SHOWN pages loaded most."""
        timed = (
            select(_read_once(PageView.path).label("path"), *TIMINGS.values())
            .where(
                *_of_visits(selection),
                func.coalesce(*TIMINGS.values()).isnot(None),
            )
            .offset(0)
            .subquery("timed")
        )
        whole_site = func.grouping(timed.c.path)
        query = (
            select(
                (whole_site == 1).label("whole_site"),
                timed.c.path,
                func.count().label("loads"),
                *(
                    func.percentile_cont(0.75).within_group(timed.c[key]).label(key)
                    for key in TIMINGS
                ),
            )
            .group_by(func.rollup(timed.c.path))
            .having(func.count() > 0)
            .order_by(desc("whole_site"), desc("loads"), timed.c.path)
            .limit(PAGES_SHOWN + 1)
        )
        return list((await _read(db, query)).all())

    async def screens_shown(
        self, db: AsyncSession, selection: WebSelection, bucket_key: str
    ) -> list[Row[Any]]:
        """(bucket, path, screens, milliseconds) of the pages on screens with nobody at them: for each
        bucket (no path), each of the PAGES_SHOWN pages longest up (no bucket), and in all (neither)."""
        shown = (
            select(
                bucket_of(bucket_key, Event.received_at).label("day"),
                func.left(Event.properties["screen"].astext, PATH_LENGTH).label("path"),
                Event.device_id,
                number_or_null(Event.properties["shown_ms"].astext).label("ms"),
            )
            .where(
                Event.app_id == selection.app_id,
                Event.name == SCREEN_SHOWN,
                *([Event.received_at >= selection.start] if selection.start else []),
                Event.received_at < selection.end,
            )
            # Read once for the three questions below, which a subquery would be read for each of.
            .cte("shown")
        )
        figures = (
            func.count(func.distinct(shown.c.device_id)).label("screens"),
            func.coalesce(func.sum(shown.c.ms), 0).label("ms"),
        )
        no_day = cast(null(), DateTime(timezone=True)).label("day")
        no_path = cast(null(), Text).label("path")
        days = select(shown.c.day, no_path, *figures).group_by(shown.c.day)
        pages = (
            select(no_day, shown.c.path, *figures)
            .where(shown.c.path.isnot(None))
            .group_by(shown.c.path)
            .order_by(desc("ms"), shown.c.path)
            .limit(PAGES_SHOWN)
            .subquery("pages")
        )
        ever = select(no_day, no_path, *figures)
        return list((await _read(db, union_all(days, select(pages), ever))).all())

    async def first_shown_at(
        self, db: AsyncSession, selection: WebSelection
    ) -> datetime | None:
        """When the first page of the range was on a screen with nobody at it."""
        return await db.scalar(
            select(func.min(Event.received_at)).where(
                Event.app_id == selection.app_id,
                Event.name == SCREEN_SHOWN,
                *([Event.received_at >= selection.start] if selection.start else []),
                Event.received_at < selection.end,
            )
        )


web_crud = WebCRUD()
