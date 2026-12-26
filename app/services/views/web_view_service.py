"""WebViewService: the Web page, one website's visits (docs/web-analytics.md)."""

from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import create_service_span
from app.models.enum_model import AppKind
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from app.services.views.dashboard_view_service import timeline_chart_config

Context = dict[str, Any]

# (title, the core's dimension), in page order.
_BREAKDOWNS = (
    ("Entry pages", "entry"),
    ("Exit pages", "exit"),
    ("Referrers", "referrer"),
    ("Campaigns", "campaign"),
    ("Countries", "country"),
    ("Cities", "city"),
    ("Browsers", "browser"),
    ("Operating systems", "os"),
    ("Device types", "device_type"),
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
        return {"text": "—", "class": "text-fg-subtle", "rating": None}
    if key == "cls":
        text = f"{value:.2f}"
    else:
        text = f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms"
    if bounds is None:
        return {"text": text, "class": "text-fg", "rating": None}
    good, poor = bounds
    if value <= good:
        return {"text": text, "class": "text-green-400", "rating": "good"}
    if value <= poor:
        return {"text": text, "class": "text-amber-400", "rating": "needs improvement"}
    return {"text": text, "class": "text-red-400", "rating": "poor"}


class WebViewService:
    def __init__(self, db: AsyncSession, request: Request) -> None:
        self._web = WebAnalyticsCoreService(db)
        self._events = AnalyticsCoreService(db)
        self._request = request

    def _path(self, route: str) -> str:
        return str(self._request.app.url_path_for(route))

    async def web_context(
        self, app_id: str | None, kind: AppKind | None, hours: int
    ) -> Context:
        """A website's visits; any other selection is asked to pick one."""
        with create_service_span("WebViewService", "web_context", app_id=app_id):
            page = {
                "app_id": app_id,
                "hours": hours,
                "pill_filters": {"app_id": app_id or ""},
                "content_url": self._path("dashboard.web.content"),
                "page_url": self._path("dashboard.web.page"),
            }
            if app_id is None or kind is not AppKind.WEB:
                return {**page, "requires_website": True}
            summary = await self._web.summary(app_id, hours)
            visits_by = await self._web.visits_by(app_id, hours)
            points = await self._events.get_timeline_data(
                app_id, hours, views_only=True
            )
            timings = await self._web.page_timings(app_id, hours)
            return {
                **page,
                "requires_website": False,
                "summary": summary,
                # Counted a moment apart: a visitor who returned in between is in the second only.
                "new_visitors": max(summary.visitors - summary.returning, 0),
                "bounce_rate": summary.bounce_rate,
                "timeline_counts": [p["count"] for p in points],
                "timeline_chart_config": timeline_chart_config(
                    [p["hour"] for p in points],
                    [p["count"] for p in points],
                    "Page views",
                ),
                "pages": await self._web.pages(app_id, hours),
                "breakdowns": [
                    {
                        "title": title,
                        "rows": visits_by[dimension],
                        # The location data's licence asks for a credit where it is shown.
                        "credit": dimension in ("country", "city")
                        and bool(visits_by[dimension]),
                    }
                    for title, dimension in _BREAKDOWNS
                ],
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
