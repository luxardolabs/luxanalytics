"""Query predicates over the events table, for every CRUD that reads it."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, Float, case, cast, null

from app.models.event_model import Event

# A WHERE clause as built by time_conditions(): SQLAlchemy boolean predicates, AND-ed by callers.
Conditions = list[ColumnElement[bool]]

# A page view, or a mobile app's screen view.
VIEWED = "screen_viewed"
# Anyone can send long paths. All are cut alike, so pages that differ only later on count as one.
PATH_LENGTH = 500


def time_conditions(
    hours: int, app_id: str | None = None, event_name: str | None = None
) -> Conditions:
    """Build standard time + app_id filter conditions. hours=0 means all time."""
    conditions: Conditions = []
    if hours > 0:
        since = datetime.now(UTC) - timedelta(hours=hours)
        conditions.append(Event.received_at >= since)
    if app_id:
        conditions.append(Event.app_id == app_id)
    if event_name:
        conditions.append(Event.name == event_name)
    return conditions


def number_or_null(raw: ColumnElement[str]) -> ColumnElement[float]:
    """The text as a number when it is one (`150`, `12.5`), else NULL, which the aggregates skip. A
    metadata value is whatever the SDK sent, so a plain CAST would fail the whole page on one "abc",
    or on a fraction too long for a double. A Swift Double prints up to 17 digits."""
    return case(
        (raw.regexp_match(r"^[0-9]{1,12}(\.[0-9]{1,30})?$"), cast(raw, Float)),
        else_=null(),
    )


def property_number(key: str) -> ColumnElement[float]:
    """A property as a number, or NULL (number_or_null)."""
    return number_or_null(Event.properties[key].astext)
