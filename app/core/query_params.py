"""The web routes' request parameters, declared once: every dashboard and apps route takes its
time window, page number, text filters and path values through these types, so the bounds are
checked where the request is parsed and the services below never see a value no query can use."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from urllib.parse import quote

from fastapi import Form, Path, Query
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
)

# Ten years of hours. The window is subtracted from "now"; far past this the date arithmetic
# underflows, and no stored event is that old.
MAX_HOURS = 24 * 365 * 10

# A page number far past any real list. `page` becomes a row offset, which the database takes only
# as a signed 64-bit integer.
MAX_PAGE = 1_000_000

# 0 is "all time".
Hours = Annotated[int, Query(ge=0, le=MAX_HOURS)]
Page = Annotated[int, Query(ge=1, le=MAX_PAGE)]

# Postgres text cannot hold a NUL byte: one in a filter or a path value is a driver error at the
# query. It is refused at parse time (422), for the query string and for the path alike.
_NO_NUL = r"^[^\x00]*$"


def empty_to_none(value: object) -> object:
    """A filter form's 'All' option submits an empty value: that is no filter."""
    return None if value == "" else value


TextFilter = Annotated[
    Annotated[str, StringConstraints(pattern=_NO_NUL)] | None,
    BeforeValidator(empty_to_none),
    Query(),
]
# Room for the longest value a website's page lists, a campaign of three tags or a cut path.
_FilterValue = Annotated[
    Annotated[str, StringConstraints(pattern=_NO_NUL, max_length=1000)] | None,
    BeforeValidator(empty_to_none),
]
# The days a date field offers: no visit is older, and the arithmetic below stays inside a calendar.
FIRST_DAY = date(2000, 1, 1)
LAST_DAY = date(2100, 1, 1)
_Day = Annotated[
    Annotated[date, Field(ge=FIRST_DAY, le=LAST_DAY)] | None,
    BeforeValidator(empty_to_none),
]


class WebQuery(BaseModel):
    """Which visits a website's page is about, as its address says: the last `hours`, or the days
    `from` to `to` (UTC, both whole) when either is given, and a filter per dimension of web_crud."""

    hours: Annotated[int, Field(ge=0, le=MAX_HOURS)] = 24
    from_day: Annotated[_Day, Field(alias="from")] = None
    to_day: Annotated[_Day, Field(alias="to")] = None

    referrer: _FilterValue = None
    campaign: _FilterValue = None
    entry: _FilterValue = None
    saw: _FilterValue = None
    exit: _FilterValue = None
    action: _FilterValue = None
    missing: _FilterValue = None
    country: _FilterValue = None
    city: _FilterValue = None
    browser: _FilterValue = None
    os: _FilterValue = None
    device_type: _FilterValue = None

    @property
    def filters(self) -> dict[str, str]:
        """{dimension: value} of the filters that are set."""
        return self.model_dump(include=set(WEB_FILTERS), exclude_none=True)

    @property
    def days(self) -> tuple[date | None, date | None] | None:
        """(first day, last day), in order; None when the range is the last `hours`."""
        first, last = self.from_day, self.to_day
        if first is None and last is None:
            return None
        return (last, first) if first and last and last < first else (first, last)

    def window(self, now: datetime) -> tuple[datetime | None, datetime]:
        """(start, end) of the range; no start is ever. It never ends after `now`, so a day still
        running is compared with as much of the day before."""
        if self.days is None:
            start = now - timedelta(hours=self.hours) if self.hours else None
            return start, now
        first, last = self.days
        start = datetime.combine(first, time(), UTC) if first else None
        end = datetime.combine(last + timedelta(days=1), time(), UTC) if last else now
        end = min(end, now)
        return start, max(end, start) if start else end


WEB_FILTERS = tuple(
    name
    for name in WebQuery.model_fields
    if name not in ("hours", "from_day", "to_day")
)

PathText = Annotated[str, Path(pattern=_NO_NUL)]

# The nav selector keeps the chosen app_id, percent-encoded, in a cookie, and a browser keeps a
# cookie of about 4 KB at most (name, value and attributes together). The encoded id may use this
# much of it. An app_id longer than 255 characters can exist (events carry any id), so the limit
# is the cookie's, not the apps column's.
MAX_ENCODED_APP_ID = 3500


def _fits_a_cookie(value: str) -> str:
    if len(quote(value, safe="")) > MAX_ENCODED_APP_ID:
        raise ValueError("too long to keep in a cookie")
    return value


# A person's id typed into a form: a device, visitor or user id, exactly as events carry it.
PersonIdForm = Annotated[str, Form(pattern=_NO_NUL, max_length=1000)]
PageForm = Annotated[int, Form(ge=1, le=MAX_PAGE)]
AppIdForm = Annotated[str, Form(pattern=_NO_NUL), AfterValidator(_fits_a_cookie)]
