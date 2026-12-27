"""WebFilterViewService: the range and filters of a website's pages, and the links that change them."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from app.core.query_params import FIRST_DAY, LAST_DAY, WebQuery
from app.core.telemetry import create_service_span
from app.schemas.web_analytics_schema import WebSelection

Context = dict[str, Any]

# What a filter's tag says before its value.
_TAGS = {
    "referrer": "From",
    "campaign": "Campaign",
    "entry": "Began on",
    "saw": "Saw",
    "exit": "Ended on",
    "action": "Did",
    "missing": "Page not found",
    "country": "Country",
    "city": "City",
    "browser": "Browser",
    "os": "System",
    "device_type": "Device",
}
_VIEWS = (
    ("dashboard.web.page", "Overview"),
    ("dashboard.web_visits.page", "Visits"),
    ("dashboard.journey.page", "Journey"),
)
# No pill's hours: none is lit while the range is days.
_NO_PILL = -1


class WebFilterViewService:
    def __init__(self, request: Request, app_id: str | None, query: WebQuery) -> None:
        self._request = request
        self._app_id = app_id
        self._query = query
        self._now = datetime.now(UTC)

    @property
    def filters(self) -> dict[str, str]:
        return self._query.filters

    @property
    def window(self) -> tuple[datetime | None, datetime]:
        return self._query.window(self._now)

    def selection(self, app_id: str) -> WebSelection:
        start, end = self.window
        return WebSelection(app_id, start, end, self._query.filters)

    def path(self, route: str) -> str:
        return str(self._request.app.url_path_for(route))

    def params(self) -> dict[str, str]:
        """The page's address as it is, without a page number. The app always: empty is All Apps."""
        return {"app_id": self._app_id or "", **self._range(), **self._query.filters}

    def url(self, route: str, **changes: str | None) -> str:
        """`route` for the same visits but for `changes`; None takes a filter away."""
        params = {
            name: value
            for name, value in {**self.params(), **changes}.items()
            if value is not None
        }
        return f"{self.path(route)}?{urlencode(params)}"

    def toggle_url(self, route: str, name: str, value: str) -> str:
        """The page with this filter, or without it when it is on."""
        on = self._query.filters.get(name) == value
        return self.url(route, **{name: None if on else value})

    def days_url(self, route: str, first: datetime, last: datetime) -> str:
        """The page for the days `first` is in to `last` is in."""
        days = {"from": f"{first:%Y-%m-%d}", "to": f"{last:%Y-%m-%d}"}
        return self.url(route, **{"hours": None, **days})

    def _range(self) -> dict[str, str]:
        if self._query.days is None:
            return {"hours": str(self._query.hours)}
        first, last = self._query.days
        return {
            name: day.isoformat()
            for name, day in (("from", first), ("to", last))
            if day is not None
        }

    def page_context(self, area: str) -> Context:
        """What the page `dashboard.<area>.page` shares with the others about a website: its time
        pills, its dates and its filters."""
        with create_service_span("WebFilterViewService", "page_context"):
            page = f"dashboard.{area}.page"
            days = self._query.days
            first, last = days or (None, None)
            return {
                "app_id": self._app_id,
                "hours": self._query.hours if days is None else _NO_PILL,
                "pill_filters": {"app_id": self._app_id or "", **self._query.filters},
                "content_url": self.path(f"dashboard.{area}.content"),
                "page_url": self.path(page),
                "filter_bar": {
                    "url": self.path(page),
                    "kept": {"app_id": self._app_id or "", **self._query.filters},
                    "from_day": first.isoformat() if first else "",
                    "to_day": last.isoformat() if last else "",
                    "first_day": FIRST_DAY.isoformat(),
                    "last_day": LAST_DAY.isoformat(),
                    "tags": [
                        {
                            "name": _TAGS[name],
                            "value": value,
                            "remove_url": self.url(page, **{name: None}),
                        }
                        for name, value in self._query.filters.items()
                    ],
                    "clear_url": self.url(page, **dict.fromkeys(self._query.filters)),
                    "views": [
                        {
                            "label": label,
                            "url": self.url(route),
                            "active": route == page,
                        }
                        for route, label in _VIEWS
                    ]
                    if self._app_id
                    else [],
                },
            }
