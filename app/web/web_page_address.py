"""The address of a website's page: the range and filters of a website's pages, and the links that change them."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from app.core.query_params import FIRST_DAY, LAST_DAY, WebQuery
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


@dataclass(frozen=True)
class WebPageAddress:
    """What the address of a website's page says, read at one moment."""

    request: Request
    app_id: str | None
    query: WebQuery
    now: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def filters(self) -> dict[str, str]:
        """None for All Apps, whose list of websites no filter narrows."""
        return self.query.filters if self.app_id else {}

    @property
    def window(self) -> tuple[datetime | None, datetime]:
        return self.query.window(self.now)

    @property
    def params(self) -> dict[str, str]:
        """The address as it is, without a page number. The app always: empty is All Apps."""
        if self.query.days is None:
            shown = {"hours": str(self.query.hours)}
        else:
            first, last = self.query.days
            shown = {
                name: day.isoformat()
                for name, day in (("from", first), ("to", last))
                if day is not None
            }
        return {"app_id": self.app_id or "", **shown, **self.filters}


def web_selection(address: WebPageAddress, app_id: str) -> WebSelection:
    start, end = address.window
    return WebSelection(app_id, start, end, address.filters)


def web_path(address: WebPageAddress, route: str) -> str:
    return str(address.request.app.url_path_for(route))


def web_url(address: WebPageAddress, route: str, **changes: str | None) -> str:
    """`route` for the same visits but for `changes`; None takes a filter away."""
    params = {
        name: value
        for name, value in {**address.params, **changes}.items()
        if value is not None
    }
    return f"{web_path(address, route)}?{urlencode(params)}"


def toggle_url(address: WebPageAddress, route: str, name: str, value: str) -> str:
    """The page with this filter, or without it when it is on."""
    on = address.filters.get(name) == value
    return web_url(address, route, **{name: None if on else value})


def days_url(
    address: WebPageAddress, route: str, first: datetime, last: datetime
) -> str:
    """The page for the days `first` is in to `last` is in."""
    days = {"from": first.date().isoformat(), "to": last.date().isoformat()}
    return web_url(address, route, **{"hours": None, **days})


def web_page_context(address: WebPageAddress, area: str) -> Context:
    """What the page `dashboard.<area>.page` shares with the others about a website: its time pills,
    its dates and its filters."""
    page = f"dashboard.{area}.page"
    filters = address.filters
    first, last = address.query.days or (None, None)
    kept = {"app_id": address.app_id or "", **filters}
    # Read when both dates are left empty.
    hours = {} if address.query.days else {"hours": str(address.query.hours)}
    return {
        "app_id": address.app_id,
        "hours": address.query.hours if address.query.days is None else _NO_PILL,
        "pill_filters": kept,
        "content_url": web_path(address, f"dashboard.{area}.content"),
        "page_url": web_path(address, page),
        "filter_bar": {
            "url": web_path(address, page),
            "kept": {**kept, **hours},
            "from_day": first.isoformat() if first else "",
            "to_day": last.isoformat() if last else "",
            "first_day": FIRST_DAY.isoformat(),
            "last_day": LAST_DAY.isoformat(),
            "tags": [
                {
                    "name": _TAGS[name],
                    "value": value,
                    "remove_url": web_url(address, page, **{name: None}),
                }
                for name, value in filters.items()
            ],
            "clear_url": web_url(address, page, **dict.fromkeys(filters)),
            "views": [
                {
                    "label": label,
                    "url": web_url(address, route),
                    "active": route == page,
                }
                for route, label in _VIEWS
            ]
            if address.app_id
            else [],
        },
    }
