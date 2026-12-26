"""What the web beacon (app/static/js/beacon.js) posts: one visitor's page views and departures."""

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, StringConstraints

# A page posts one or two events at a time; this leaves room for a queue, not for a flood.
MAX_WEB_EVENTS = 20
# Several times a full batch of ordinary events.
WEB_BODY_MAX_BYTES = 64 * 1024
HOST = re.compile(
    r"(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
)
# An hour: past it a timing is a suspended tab or a wrong clock, not a page.
LONGEST_TIMING_MS = 3_600_000
LARGEST_SHIFT = 1000


def _path_only(value: object) -> object:
    """The path alone: a query string or fragment can hold a token or a name."""
    return re.split(r"[?#]", value, maxsplit=1)[0] if isinstance(value, str) else value


def _host_or_none(value: object) -> str | None:
    """A host name, or nothing: a full referrer can hold a search or a private path."""
    if isinstance(value, str) and HOST.fullmatch(value.lower()):
        return value.lower()
    return None


def _whole_characters(value: object) -> object:
    """A tag cut inside an emoji ends in half a character, which no database stores: the half goes,
    the page view stays."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="ignore").decode()
    return value


def _measured(value: object, limit: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if 0 <= value <= limit else None


def _milliseconds(value: object) -> int | None:
    """Whole milliseconds, or nothing: a browser that reports nonsense keeps its page view."""
    measured = _measured(value, LONGEST_TIMING_MS)
    return None if measured is None else round(measured)


def _shift(value: object) -> float | None:
    measured = _measured(value, LARGEST_SHIFT)
    return None if measured is None else round(measured, 4)


Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
PagePath = Annotated[
    str,
    BeforeValidator(_path_only),
    StringConstraints(min_length=1, max_length=2000, pattern=r"^/"),
]
HostName = Annotated[str | None, BeforeValidator(_host_or_none)]
Milliseconds = Annotated[int | None, BeforeValidator(_milliseconds)]
LayoutShift = Annotated[float | None, BeforeValidator(_shift)]
Label = Annotated[
    str, BeforeValidator(_whole_characters), StringConstraints(max_length=200)
]


class WebEvent(BaseModel):
    """One page opened (`view`) or left (`leave`). A page hidden more than once sends a `leave` each
    time, with the time visible since the last one; `view_id` ties them to their page view."""

    id: Identifier
    type: Literal["view", "leave"]
    view_id: Identifier
    timestamp: str = Field(max_length=40, description="ISO8601 timestamp string")
    path: PagePath

    referrer_host: HostName = None
    utm_source: Label | None = None
    utm_medium: Label | None = None
    utm_campaign: Label | None = None
    utm_term: Label | None = None
    utm_content: Label | None = None

    visible_ms: Milliseconds = None
    load_ms: Milliseconds = None
    ttfb_ms: Milliseconds = None
    lcp_ms: Milliseconds = None
    inp_ms: Milliseconds = None
    cls: LayoutShift = None


class WebEventBatch(BaseModel):
    """No user id: anyone can post here, and a user's profile gathers every app's events by it."""

    visitor_id: Identifier
    # Whether the browser kept the id. When it did not, every page it opens has another.
    visitor_kept: bool = False
    session_id: Identifier
    screen_resolution: str | None = Field(None, max_length=20)
    locale: str | None = Field(None, max_length=35)
    timezone: str | None = Field(None, max_length=64)
    events: list[WebEvent] = Field(min_length=1, max_length=MAX_WEB_EVENTS)


# The body in the OpenAPI document. The route reads the raw body itself, after it has checked the
# site, because FastAPI parses a declared body before any dependency runs.
_BODY_SCHEMA = WebEventBatch.model_json_schema(
    ref_template="#/components/schemas/{model}"
)
WEB_BODY_COMPONENTS: dict[str, Any] = {
    **_BODY_SCHEMA.pop("$defs", {}),
    "WebEventBatch": _BODY_SCHEMA,
}
WEB_OPENAPI: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "description": f"One visitor's events, at most {WEB_BODY_MAX_BYTES // 1024} KB.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/WebEventBatch"}
            }
        },
    }
}
