"""Query predicates and expressions the CRUDs share."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Float,
    SQLColumnExpression,
    Text,
    case,
    cast,
    func,
    literal,
    null,
)

from app.core.constants import VISITOR_NOT_KEPT
from app.core.visible_text import DRAWN_TEXT
from app.models.event_model import Event

# A WHERE clause as built by time_conditions(): SQLAlchemy boolean predicates, AND-ed by callers.
Conditions = list[ColumnElement[bool]]

# A page view, or a mobile app's screen view.
VIEWED = "screen_viewed"
# What a visitor did on a website, and what the dashboard calls each.
ACTIONS = {
    "link_clicked": "Link",
    "file_downloaded": "Download",
    "form_submitted": "Form",
    "action_performed": "Action",
}
# The properties action_done names one by, in its order.
ACTION_NAMES = ("label", "link_host", "file")
# Anyone can send long paths. All are cut alike, so pages that differ only later on count as one.
PATH_LENGTH = 500
LABEL_LENGTH = 200

# Fixed-width buckets are binned from midnight UTC, so a 6-hour bucket is 00/06/12/18.
_BIN_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)
_BIN_STRIDES = {
    "5min": timedelta(minutes=5),
    "30min": timedelta(minutes=30),
    "6hour": timedelta(hours=6),
}
_TRUNC_UNITS = {"1hour": "hour", "1day": "day", "1week": "week", "1month": "month"}


def bucket_of(
    bucket_key: str, moment: SQLColumnExpression[datetime]
) -> ColumnElement[datetime]:
    """The start of the timeline bucket `moment` falls in, built from SQLAlchemy constructs with
    every unit and stride a bound value, so no SQL is text (fw.no_dynamic_column_sort)."""
    if bucket_key in _BIN_STRIDES:
        return func.date_bin(
            literal(_BIN_STRIDES[bucket_key]), moment, literal(_BIN_ORIGIN)
        )
    if bucket_key in _TRUNC_UNITS:
        return func.date_trunc(_TRUNC_UNITS[bucket_key], moment, "UTC")
    raise ValueError(f"Invalid bucket key: {bucket_key}")


def drawn_part(value: SQLColumnExpression[Any]) -> ColumnElement[str | None]:
    """The value without the characters at its ends that draw nothing; NULL when no other is left."""
    return func.substring(value, DRAWN_TEXT)


def label_of(value: SQLColumnExpression[Any]) -> ColumnElement[str | None]:
    return drawn_part(func.left(drawn_part(value), LABEL_LENGTH))


def action_done(
    label: ColumnElement[Any], link_host: ColumnElement[Any], file: ColumnElement[Any]
) -> ColumnElement[str]:
    """What an event of ACTIONS did, as "Link: apps.example": by the name the site gave it, or else
    where it led."""
    return func.concat_ws(
        ": ",
        case(ACTIONS, value=Event.name),
        func.coalesce(label_of(label), label_of(link_host), label_of(file)),
    )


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


def page_view_key(
    view_id: ColumnElement[str],
    session_id: SQLColumnExpression[Any],
    visitor_id: SQLColumnExpression[Any],
    path: SQLColumnExpression[Any],
    event_id: SQLColumnExpression[Any],
    kept: ColumnElement[bool],
) -> ColumnElement[str]:
    """`page_views.view_key` of an event. The visitor and the visit are in it, so no one adds to
    another's page view by repeating its id; and what a browser that keeps no ids sends stays apart, because
    it counts as no visit. Each part is hashed first: a sender chooses them, and could
    move a character from one to the next."""
    parts = (session_id, visitor_id, path, case((kept, ""), else_=VISITOR_NOT_KEPT))
    return func.coalesce(
        func.md5(
            func.md5(func.nullif(view_id, ""), type_=Text).concat(
                func.concat(*(func.md5(func.coalesce(part, "")) for part in parts))
            )
        ),
        cast(event_id, Text),
    )


def property_number(key: str) -> ColumnElement[float]:
    """A property as a number, or NULL (number_or_null)."""
    return number_or_null(Event.properties[key].astext)
