"""Website analytics: the figures of the Web page, and a website's part of the Journey page."""

import math
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import create_service_span
from app.core.timeline import (
    filled_timeline,
    next_bucket,
    timeline_bucket,
)
from app.crud.web_crud import MISSING, STEPS_SHOWN, TIMINGS, web_crud
from app.models.visit_model import Visit
from app.schemas.web_analytics_schema import (
    PageDwell,
    ScreensShown,
    TimelinePoint,
    ValueVisits,
    VisitStep,
    VisitSummary,
    WebSelection,
    WebsiteJourney,
    WebsiteTotals,
    WebsiteVisit,
)

# How many the Journey page lists: pages visits begin and end on, and its most viewed ones.
JOURNEY_PAGES = 20
POPULAR_PAGES = 10


def _seconds(milliseconds: float) -> float:
    return round(milliseconds / 1000, 1)


def _value_visits(rows: Sequence[Row[Any]]) -> list[ValueVisits]:
    return [
        ValueVisits(
            value=row.value, visits=row.visits, bounces=row.bounces, acted=row.acted
        )
        for row in rows
    ]


def _known(*values: str | None) -> list[str]:
    return [value for value in values if value]


def _website_visit(visit: Visit) -> WebsiteVisit:
    campaign = " / ".join(
        _known(visit.utm_source, visit.utm_medium, visit.utm_campaign)
    )
    return WebsiteVisit(
        session_id=visit.session_id,
        received_at=visit.received_at,
        page_views=visit.page_views,
        actions=visit.actions,
        seconds=None if visit.visible_ms is None else round(visit.visible_ms / 1000),
        entry=visit.entry,
        exit=visit.exit,
        came_by=_known(visit.referrer_host, campaign),
        place=_known(visit.city, visit.country),
        used=_known(visit.device_type, visit.browser, visit.os),
    )


def _bucket_key(since: datetime, until: datetime) -> str:
    key, _ = timeline_bucket(max(math.ceil((until - since) / timedelta(hours=1)), 1))
    return key


def _hours(milliseconds: float) -> float:
    return round(milliseconds / 3_600_000, 1)


class WebAnalyticsCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def summary(self, selection: WebSelection) -> VisitSummary:
        with create_service_span(
            "WebAnalyticsCoreService", "summary", app_id=selection.app_id
        ):
            views, unkept, visitors = await web_crud.view_counts(self.db, selection)
            visits, bounces, acted, per_visit = await web_crud.visit_counts(
                self.db, selection
            )
            time = await web_crud.time_on_page(self.db, selection)
            return VisitSummary(
                views=views,
                unkept_views=unkept,
                visitors=visitors,
                returning=await web_crud.returning_visitors(self.db, selection),
                visits=visits,
                bounces=bounces,
                acted=acted,
                views_per_visit=round(float(per_visit or 0), 1),
                median_seconds=_seconds(time[0].median) if time else None,
            )

    async def summary_before(self, selection: WebSelection) -> VisitSummary | None:
        """The summary of the period of the same length just before; None when there is none, or the
        website was not counted, or its events are gone, for a part of it."""
        with create_service_span(
            "WebAnalyticsCoreService", "summary_before", app_id=selection.app_id
        ):
            before = selection.before()
            if before is None or before.start is None:
                return None
            first = await web_crud.first_view_at(self.db, selection.app_id)
            if first is None or first > before.start:
                return None
            return await self.summary(before)

    async def visits_by(self, selection: WebSelection) -> dict[str, list[ValueVisits]]:
        """Visits by entry and exit page, referrer, campaign, place, browser, system and device, by
        what was done (`action`) and by the pages that were not there (`missing`)."""
        with create_service_span(
            "WebAnalyticsCoreService", "visits_by", app_id=selection.app_id
        ):
            found = await web_crud.visits_by(self.db, selection)
            found["action"] = await web_crud.visits_by_action(self.db, selection)
            found["missing"] = await web_crud.visits_by_missing_page(self.db, selection)
            return {name: _value_visits(rows) for name, rows in found.items()}

    async def timeline(self, selection: WebSelection) -> list[TimelinePoint]:
        """Page views per bucket of the range, empty buckets too."""
        with create_service_span(
            "WebAnalyticsCoreService", "timeline", app_id=selection.app_id
        ):
            first = await web_crud.first_plotted_at(self.db, selection)
            if first is None:
                return []
            # The buckets fit what is drawn: a range may begin long before the website did.
            until = selection.end - timedelta(microseconds=1)
            since = max(selection.start, first) if selection.start else first
            key = _bucket_key(since, until)
            counted = await web_crud.timeline(self.db, selection, key)
            return [
                TimelinePoint(start=start, end=next_bucket(key, start), views=views)
                for start, views in filled_timeline(counted, key, since, until)
            ]

    async def screens_shown(self, selection: WebSelection) -> ScreensShown | None:
        """The website's screens with nobody at them; None when none was on. No filter picks one: a
        filter picks visits, and a screen makes none."""
        with create_service_span(
            "WebAnalyticsCoreService", "screens_shown", app_id=selection.app_id
        ):
            first = await web_crud.first_shown_at(self.db, selection)
            if first is None:
                return None
            until = selection.end - timedelta(microseconds=1)
            key = _bucket_key(first, until)
            # A screen is on or not for a day: an hour's count would say less.
            key = key if key in ("1week", "1month") else "1day"
            rows = await web_crud.screens_shown(self.db, selection, key)
            days = sorted((row.day, row.screens) for row in rows if row.day)
            [ever] = [row for row in rows if not row.day and row.path is None]
            return ScreensShown(
                screens=ever.screens,
                hours=_hours(ever.ms),
                days=filled_timeline(days, key, first, until),
                pages=[
                    (row.path, row.screens, _hours(row.ms)) for row in rows if row.path
                ],
            )

    async def pages(self, selection: WebSelection) -> list[dict[str, Any]]:
        """The most viewed pages: views, visitors, and seconds looked at (None when no browser
        reported any)."""
        with create_service_span(
            "WebAnalyticsCoreService", "pages", app_id=selection.app_id
        ):
            pages = await web_crud.pages(self.db, selection)
            times = {
                row.path: row
                for row in await web_crud.time_on_page(
                    self.db, selection, [page.path for page in pages]
                )
            }
            return [
                {
                    "path": page.path,
                    "views": page.views,
                    "visitors": page.visitors,
                    "median_seconds": _seconds(times[page.path].median)
                    if page.path in times
                    else None,
                }
                for page in pages
            ]

    async def page_timings(self, selection: WebSelection) -> list[dict[str, Any]]:
        """How fast pages were for three loads in four: the whole site (no path), then each page."""
        with create_service_span(
            "WebAnalyticsCoreService", "page_timings", app_id=selection.app_id
        ):
            return [
                {
                    "path": None if row.whole_site else row.path,
                    "loads": row.loads,
                    **{key: getattr(row, key) for key in TIMINGS},
                }
                for row in await web_crud.page_timings(self.db, selection)
            ]

    async def visits(
        self, selection: WebSelection, *, skip: int, limit: int
    ) -> tuple[list[WebsiteVisit], int]:
        with create_service_span(
            "WebAnalyticsCoreService", "visits", app_id=selection.app_id
        ):
            visits, total = await web_crud.visits(
                self.db, selection, skip=skip, limit=limit
            )
            return [_website_visit(visit) for visit in visits], total

    async def visit(
        self, app_id: str, session_id: str
    ) -> tuple[WebsiteVisit, list[VisitStep], bool] | None:
        """A visit, its first pages and actions in order, and whether there are more."""
        with create_service_span(
            "WebAnalyticsCoreService", "visit", app_id=app_id, session_id=session_id
        ):
            visit = await web_crud.visit(self.db, app_id, session_id)
            if visit is None:
                return None
            steps = [
                VisitStep(
                    at=page.viewed_at,
                    text=page.path,
                    is_page=True,
                    seconds=None
                    if page.visible_ms is None
                    else _seconds(page.visible_ms),
                    missing=page.status in MISSING,
                )
                for page in await web_crud.visit_pages(self.db, app_id, session_id)
            ]
            steps += [
                VisitStep(at=at, text=done, is_page=False)
                for at, done in await web_crud.visit_actions(
                    self.db, app_id, session_id
                )
            ]
            steps.sort(key=lambda step: (step.at, not step.is_page))
            more = len(steps) > STEPS_SHOWN
            return _website_visit(visit), steps[:STEPS_SHOWN], more

    async def websites(
        self, app_ids: Collection[str], start: datetime | None, end: datetime
    ) -> dict[str, WebsiteTotals]:
        """Each website's visits in the range, by app_id; one with none has zeros."""
        with create_service_span("WebAnalyticsCoreService", "websites"):
            totals = {app_id: WebsiteTotals(app_id=app_id) for app_id in app_ids}
            for row in await web_crud.website_visits(self.db, app_ids, start, end):
                totals[row.app_id] = WebsiteTotals(**row._mapping)
            return totals

    async def websites_before(
        self, app_ids: Collection[str], start: datetime | None, end: datetime
    ) -> dict[str, WebsiteTotals]:
        """`websites` over the period of the same length just before, of those that were counted for
        all of it."""
        with create_service_span("WebAnalyticsCoreService", "websites_before"):
            if start is None or end <= start:
                return {}
            since = start - (end - start)
            counted = [
                app_id
                for app_id in app_ids
                if (first := await web_crud.first_view_at(self.db, app_id))
                and first <= since
            ]
            return await self.websites(counted, since, start)

    async def journey(self, selection: WebSelection) -> WebsiteJourney:
        with create_service_span(
            "WebAnalyticsCoreService", "journey", app_id=selection.app_id
        ):
            visits_by = await web_crud.visits_by(self.db, selection, JOURNEY_PAGES)
            pages = await web_crud.pages(self.db, selection)
            times = {
                row.path: row
                for row in await web_crud.time_on_page(
                    self.db, selection, [page.path for page in pages]
                )
            }
            return WebsiteJourney(
                summary=await self.summary(selection),
                popular_pages=[
                    (page.path, page.views) for page in pages[:POPULAR_PAGES]
                ],
                transitions=await web_crud.transitions(self.db, selection),
                entry_points=[(row.value, row.visits) for row in visits_by["entry"]],
                exit_pages=[(row.value, row.visits) for row in visits_by["exit"]],
                dwell_times=[
                    PageDwell(
                        screen=page.path,
                        visits=page.views,
                        avg_seconds=_seconds(times[page.path].average),
                        median_seconds=_seconds(times[page.path].median),
                        max_seconds=round(times[page.path].longest / 1000),
                    )
                    for page in pages
                    if page.path in times
                ],
            )
