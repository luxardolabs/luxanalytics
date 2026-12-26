"""Website analytics: the figures of the Web page, and a website's part of the Journey page."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import create_service_span
from app.crud.web_crud import TIMINGS, web_crud
from app.schemas.web_analytics_schema import PageDwell, VisitSummary, WebsiteJourney

# How many the Journey page lists: pages visits begin and end on, and its most viewed ones.
JOURNEY_PAGES = 20
POPULAR_PAGES = 10


def _seconds(milliseconds: float) -> float:
    return round(milliseconds / 1000, 1)


class WebAnalyticsCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def summary(self, app_id: str, hours: int) -> VisitSummary:
        with create_service_span("WebAnalyticsCoreService", "summary", app_id=app_id):
            views, unkept, visitors = await web_crud.view_counts(self.db, app_id, hours)
            visits, bounces, per_visit = await web_crud.visit_counts(
                self.db, app_id, hours
            )
            time = await web_crud.time_on_page(self.db, app_id, hours)
            return VisitSummary(
                views=views,
                unkept_views=unkept,
                visitors=visitors,
                returning=await web_crud.returning_visitors(self.db, app_id, hours),
                visits=visits,
                bounces=bounces,
                views_per_visit=round(float(per_visit or 0), 1),
                median_seconds=_seconds(time[0].median) if time else None,
            )

    async def visits_by(
        self, app_id: str, hours: int
    ) -> dict[str, list[tuple[str, int]]]:
        """Visits by entry and exit page, referrer, campaign, place, browser, system and device."""
        with create_service_span("WebAnalyticsCoreService", "visits_by", app_id=app_id):
            return await web_crud.visits_by(self.db, app_id, hours)

    async def pages(self, app_id: str, hours: int) -> list[dict[str, Any]]:
        """The most viewed pages: views, visitors, and seconds looked at (None when no browser
        reported any)."""
        with create_service_span("WebAnalyticsCoreService", "pages", app_id=app_id):
            pages = await web_crud.pages(self.db, app_id, hours)
            times = {
                row.path: row
                for row in await web_crud.time_on_page(
                    self.db, app_id, hours, [page.path for page in pages]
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

    async def page_timings(self, app_id: str, hours: int) -> list[dict[str, Any]]:
        """How fast pages were for three loads in four: the whole site (no path), then each page."""
        with create_service_span(
            "WebAnalyticsCoreService", "page_timings", app_id=app_id
        ):
            return [
                {
                    "path": None if row.whole_site else row.path,
                    "loads": row.loads,
                    **{key: getattr(row, key) for key in TIMINGS},
                }
                for row in await web_crud.page_timings(self.db, app_id, hours)
            ]

    async def journey(self, app_id: str, hours: int) -> WebsiteJourney:
        with create_service_span("WebAnalyticsCoreService", "journey", app_id=app_id):
            visits_by = await web_crud.visits_by(self.db, app_id, hours, JOURNEY_PAGES)
            pages = await web_crud.pages(self.db, app_id, hours)
            times = {
                row.path: row
                for row in await web_crud.time_on_page(
                    self.db, app_id, hours, [page.path for page in pages]
                )
            }
            return WebsiteJourney(
                summary=await self.summary(app_id, hours),
                popular_pages=[
                    (page.path, page.views) for page in pages[:POPULAR_PAGES]
                ],
                transitions=await web_crud.transitions(self.db, app_id, hours),
                entry_points=visits_by["entry"],
                exit_pages=visits_by["exit"],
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
