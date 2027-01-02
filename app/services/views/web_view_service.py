"""WebViewService: the Web page, one website's visits, and the visits behind its figures
(docs/web-analytics.md)."""

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import fetch_page
from app.core.query_params import WebQuery
from app.core.telemetry import create_service_span
from app.models.enum_model import AppKind
from app.schemas.web_analytics_schema import (
    NO_REFERRER,
    TimelinePoint,
    ValueVisits,
    VisitSummary,
    WebSelection,
    WebsiteVisit,
)
from app.services.core.app_core_service import AppCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from app.services.views.dashboard_view_service import panel_url, timeline_chart_config
from app.web.web_page_address import (
    WebPageAddress,
    days_url,
    toggle_url,
    web_page_context,
    web_path,
    web_selection,
    web_url,
)

Context = dict[str, Any]

_PAGE = "dashboard.web.page"
_VISITS_PAGE = "dashboard.web_visits.page"
VISITS_PER_PAGE = 50
NEWEST_VISITS = 10
LONGEST_ADDRESS = 7500

# (title, the core's dimension, also its filter), in page order.
_BREAKDOWNS = (
    ("Referrers", "referrer"),
    ("Campaigns", "campaign"),
    ("What visitors did", "action"),
    ("Entry pages", "entry"),
    ("Exit pages", "exit"),
    ("Pages not found", "missing"),
    ("Countries", "country"),
    ("Cities", "city"),
    ("Device types", "device_type"),
    ("Browsers", "browser"),
    ("Operating systems", "os"),
)

# Each timing: its heading, and the published Web Vitals bounds (web.dev/articles/vitals): good up
# to the first, poor past the second. The load event has none.
_TIMINGS: tuple[tuple[str, str, tuple[float, float] | None], ...] = (
    ("load_ms", "Load", None),
    ("ttfb_ms", "Server response (TTFB)", (800, 1800)),
    ("lcp_ms", "Main content (LCP)", (2500, 4000)),
    ("inp_ms", "Interaction (INP)", (200, 500)),
    ("cls", "Layout shift (CLS)", (0.1, 0.25)),
)


def _timing_cell(
    key: str, value: float | None, bounds: tuple[float, float] | None
) -> Context:
    if value is None:
        return {"text": "—", "tone": "quiet", "rating": None}
    if key == "cls":
        text = f"{value:.2f}"
    else:
        text = f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms"
    if bounds is None:
        return {"text": text, "tone": "plain", "rating": None}
    good, poor = bounds
    if value <= good:
        return {"text": text, "tone": "good", "rating": "good"}
    if value <= poor:
        return {"text": text, "tone": "fair", "rating": "needs improvement"}
    return {"text": text, "tone": "bad", "rating": "poor"}


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value}%"


def _change(
    now: float | None, was: float | None, *, points: bool = False, good: int = 1
) -> Context | None:
    """The change since the period before: relative, or in `points` for a percentage. `good` is 1
    when more is better, -1 when less is, 0 when neither."""
    if now is None or was is None or (was == 0 and not points):
        return None
    difference = now - was if points else (now - was) / was * 100
    shown = round(difference, 1) if points else round(difference)
    if now == was:
        text, tone = "no change", "quiet"
    else:
        sign = "+" if difference > 0 else "-"
        if shown:
            text = f"{shown:+} pts" if points else f"{shown:+,}%"
        else:
            text = f"{sign}<0.1 pts" if points else f"{sign}<1%"
        better = difference * good
        tone = "good" if better > 0 else "bad" if better < 0 else "quiet"
    return {"text": text, "tone": tone}


def _tiles(now: VisitSummary, was: VisitSummary | None) -> list[Context]:
    """The figures, each with what it was in the period before when there is one."""

    def tile(
        title: str,
        read: Callable[[VisitSummary], float | None],
        note: str | None = None,
        *,
        kind: str = "count",
        good: int = 1,
    ) -> Context:
        value = read(now)
        before = read(was) if was else None

        def shown(figure: float | None) -> str:
            if figure is None:
                return "—"
            if kind == "percent":
                return _percent(figure)
            if kind == "seconds":
                return f"{figure}s"
            return f"{figure:,}"

        return {
            "title": title,
            "value": shown(value),
            "note": note,
            "before": shown(before) if was else None,
            "change": _change(value, before, points=kind == "percent", good=good),
        }

    return [
        tile("Visitors", lambda s: s.visitors),
        tile("Visits", lambda s: s.visits),
        tile("Page views", lambda s: s.views),
        tile(
            "Did something",
            lambda s: s.action_rate,
            "Visits with an action",
            kind="percent",
        ),
        tile(
            "Bounce rate",
            lambda s: s.bounce_rate,
            "Visits of one page view",
            kind="percent",
            good=-1,
        ),
        tile("New visitors", lambda s: s.new, "One visit so far"),
        tile("Returning visitors", lambda s: s.returning, "More than one visit"),
        tile("Pages per visit", lambda s: s.views_per_visit),
        tile(
            "Time on page",
            lambda s: s.median_seconds,
            "Median, while visible",
            kind="seconds",
        ),
    ]


class WebViewService:
    def __init__(
        self,
        db: AsyncSession,
        request: Request,
        app_id: str | None,
        query: WebQuery | None = None,
    ) -> None:
        self._web = WebAnalyticsCoreService(db)
        self._apps = AppCoreService(db)
        self._request = request
        self._app_id = app_id
        self._address = WebPageAddress(request, app_id, query or WebQuery())

    async def web_context(self, kind: AppKind | None) -> Context:
        """A website's visits; every website's totals for All Apps; any other selection is asked to
        pick a website."""
        with create_service_span("WebViewService", "web_context", app_id=self._app_id):
            page = web_page_context(self._address, "web")
            if self._app_id is None:
                websites = await self._websites()
                return {
                    **page,
                    "requires_website": not websites,
                    "websites": websites,
                    "screens": None,
                }
            if kind is not AppKind.WEB:
                return {**page, "requires_website": True, "websites": []}
            selection = web_selection(self._address, self._app_id)
            summary = await self._web.summary(selection)
            shown = {
                **page,
                "requires_website": False,
                "websites": [],
                **await self._screens(selection),
            }
            if not summary.views:
                return {**shown, "summary": summary}
            before = await self._web.summary_before(selection)
            visits_by = await self._web.visits_by(selection)
            newest, total = await self._web.visits(
                selection, skip=0, limit=NEWEST_VISITS
            )
            return {
                **shown,
                "summary": summary,
                "tiles": _tiles(summary, before),
                "compared_with": selection.before() if before else None,
                "has_period_before": selection.before() is not None,
                **self._timeline(await self._web.timeline(selection)),
                "pages": [
                    {**row, **self._link("saw", row["path"])}
                    for row in await self._web.pages(selection)
                ],
                "breakdowns": [
                    {
                        "title": title,
                        "rows": self._rows(name, visits_by[name]),
                        # The location data's licence asks for a credit where it is shown.
                        "credit": name in ("country", "city") and bool(visits_by[name]),
                    }
                    for title, name in _BREAKDOWNS
                ],
                "visits": [self._visit(visit) for visit in newest],
                "visits_total": total,
                "visits_url": web_url(self._address, _VISITS_PAGE),
                **self._timings(await self._web.page_timings(selection)),
            }

    async def visits_context(self, kind: AppKind | None, page: int) -> Context:
        """The visits behind the figures, the latest first."""
        with create_service_span(
            "WebViewService", "visits_context", app_id=self._app_id
        ):
            context = web_page_context(self._address, "web_visits")
            if self._app_id is None or kind is not AppKind.WEB:
                return {**context, "requires_website": True}
            selection: WebSelection = web_selection(self._address, self._app_id)
            visits, pagination = await fetch_page(
                partial(self._web.visits, selection),
                page=page,
                per_page=VISITS_PER_PAGE,
            )
            return {
                **context,
                "requires_website": False,
                "visits": [self._visit(visit) for visit in visits],
                "pagination": pagination,
                "pagination_base_url": web_path(self._address, _VISITS_PAGE),
                "query_params": self._address.params,
            }

    async def visit_context(self, session_id: str) -> Context:
        """One visit's pages and actions, in order."""
        with create_service_span(
            "WebViewService",
            "visit_context",
            app_id=self._app_id,
            session_id=session_id,
        ):
            found = (
                await self._web.visit(self._app_id, session_id)
                if self._app_id
                else None
            )
            if found is None:
                return {"visit": None}
            visit, steps, more = found
            return {
                "visit": self._visit(visit),
                "began": visit.received_at,
                "exit": visit.exit,
                "steps": steps,
                "more_steps": more,
                # Everything else that arrived for this visit, event by event.
                "events_url": panel_url(
                    self._request,
                    "dashboard.sessions.detail_panel",
                    "session_id",
                    session_id,
                    self._app_id,
                ),
            }

    async def _screens(self, selection: WebSelection) -> Context:
        """The screens with nobody at them, for a page that no filter narrows to some visits."""
        with create_service_span("WebViewService", "_screens", app_id=self._app_id):
            screens = (
                None if selection.filters else await self._web.screens_shown(selection)
            )
            if screens is None:
                return {"screens": None}
            chart = timeline_chart_config(
                [day.isoformat() for day, _ in screens.days],
                [count for _, count in screens.days],
                "Screens on",
            )
            chart["options"]["scales"]["x"]["time"] = {
                "unit": "day",
                "tooltipFormat": "MMM d",
            }
            return {"screens": screens, "screens_chart_config": chart}

    async def _websites(self) -> list[Context]:
        """Every website with its visits in the range, the most visited first."""
        with create_service_span("WebViewService", "_websites"):
            names = {
                app.app_id: app.name or app.app_id
                for app in await self._apps.get_all_apps(include_inactive=True)
                if app.kind is AppKind.WEB
            }
            start, end = self._address.window
            totals = await self._web.websites(names, start, end)
            before = await self._web.websites_before(names, start, end)
            rows = [
                {
                    "name": names[app_id],
                    "url": web_url(self._address, _PAGE, app_id=app_id),
                    "visitors": site.visitors,
                    "visits": site.visits,
                    "change": _change(site.visits, before[app_id].visits)
                    if app_id in before
                    else None,
                    "bounce_rate": _percent(site.bounce_rate),
                    "action_rate": _percent(site.action_rate),
                }
                for app_id, site in totals.items()
            ]
            return sorted(rows, key=lambda row: (-row["visits"], row["name"]))

    def _link(self, name: str, value: str) -> Context:
        url = toggle_url(self._address, _PAGE, name, value)
        return {
            # A web server answers a longer address with an error.
            "url": url if len(url) <= LONGEST_ADDRESS else None,
            "active": self._address.filters.get(name) == value,
        }

    def _rows(self, name: str, values: list[ValueVisits]) -> list[Context]:
        most = max((value.visits for value in values), default=1)
        return [
            {
                "text": value.value,
                **self._link(name, value.value),
                "visits": value.visits,
                "share": round(value.visits / most * 100, 1),
                "bounce_rate": _percent(value.bounce_rate),
                "action_rate": _percent(value.action_rate),
            }
            for value in values
        ]

    def _timeline(self, points: list[TimelinePoint]) -> Context:
        """The chart, and the page each of its points leads to: the days the point covers. A point
        of a chart of one day, or of the last 24 hours, leads nowhere: its day is no narrower."""
        one_day = not points or points[-1].start - points[0].start <= timedelta(days=1)
        return {
            "timeline_chart_config": timeline_chart_config(
                [point.start.isoformat() for point in points],
                [point.views for point in points],
                "Page views",
            ),
            "point_urls": None
            if one_day
            else [
                days_url(
                    self._address,
                    _PAGE,
                    point.start,
                    point.end - timedelta(microseconds=1),
                )
                # One without page views leads to an empty page.
                if point.views
                else None
                for point in points
            ],
        }

    def _visit(self, visit: WebsiteVisit) -> Context:
        return {
            "at": visit.received_at,
            "place": ", ".join(visit.place),
            "with": ", ".join(visit.used),
            "source": ", ".join(visit.came_by) or NO_REFERRER,
            "entry": visit.entry,
            "pages": visit.page_views,
            "actions": visit.actions,
            "seconds": visit.seconds,
            "url": panel_url(
                self._request,
                "dashboard.web_visits.detail_panel",
                "session_id",
                visit.session_id,
                self._app_id,
            ),
        }

    @staticmethod
    def _timings(timings: list[Context]) -> Context:
        return {
            "timing_columns": [
                "Page",
                {"label": "Loads", "class": "text-right"},
                *(heading for _, heading, _ in _TIMINGS),
            ],
            "timings": [
                {
                    "path": row["path"],
                    "loads": row["loads"],
                    "cells": [
                        _timing_cell(key, row[key], bounds)
                        for key, _, bounds in _TIMINGS
                    ],
                }
                for row in timings
            ],
        }
