"""What the web beacon (app/static/js/beacon.js) posts: one visitor's page views and departures."""

import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    model_validator,
)

# A page posts one or two events at a time; this leaves room for a queue, not for a flood.
MAX_WEB_EVENTS = 20
# Several times a full batch of ordinary events.
WEB_BODY_MAX_BYTES = 64 * 1024
HOST = re.compile(
    r"(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
)
# A host a link leads to: a browser also opens one with an underscore, which no site is served from.
_LINKED_HOST = re.compile(r"[a-z0-9_]([a-z0-9_.-]{0,251}[a-z0-9_])?")
# An hour: past it a timing is a suspended tab or a wrong clock, not a page.
LONGEST_TIMING_MS = 3_600_000
LARGEST_SHIFT = 1000


class ScriptErrorType(StrEnum):
    """What a script error can be: the errors JavaScript defines, and the browser's own that a page
    meets in ordinary use (a request, storage, media or a permission that failed)."""

    ERROR = "Error"
    AGGREGATE = "AggregateError"
    EVAL = "EvalError"
    RANGE = "RangeError"
    REFERENCE = "ReferenceError"
    SYNTAX = "SyntaxError"
    TYPE = "TypeError"
    URI = "URIError"
    ABORT = "AbortError"
    DATA_CLONE = "DataCloneError"
    HIERARCHY_REQUEST = "HierarchyRequestError"
    INVALID_ACCESS = "InvalidAccessError"
    INVALID_CHARACTER = "InvalidCharacterError"
    INVALID_STATE = "InvalidStateError"
    NETWORK = "NetworkError"
    NOT_ALLOWED = "NotAllowedError"
    NOT_FOUND = "NotFoundError"
    NOT_READABLE = "NotReadableError"
    NOT_SUPPORTED = "NotSupportedError"
    QUOTA_EXCEEDED = "QuotaExceededError"
    SECURITY = "SecurityError"
    TIMEOUT = "TimeoutError"


def _path_only(value: object) -> object:
    """The path alone: a query string or fragment can hold a token or a name."""
    return re.split(r"[?#]", value, maxsplit=1)[0] if isinstance(value, str) else value


def _host_or_none(value: object) -> str | None:
    """A host name, or nothing: a full referrer can hold a search or a private path."""
    if isinstance(value, str) and HOST.fullmatch(value.lower()):
        return value.lower()
    return None


def _linked_host_or_none(value: object) -> str | None:
    if isinstance(value, str) and _LINKED_HOST.fullmatch(value.lower()):
        return value.lower()
    return None


def _script_error_type(value: object) -> object:
    """A type the browser defines; any other is an `Error`. A page can throw anything and call it
    anything, a person's name included."""
    known = isinstance(value, str) and value in ScriptErrorType
    return value if known else ScriptErrorType.ERROR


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


def _percentage(value: object) -> int | None:
    measured = _measured(value, 100)
    return None if measured is None else round(measured)


def _status(value: object) -> int | None:
    """An HTTP status, or nothing: a browser that does not report one says 0."""
    measured = _measured(value, 599)
    return None if measured is None or measured < 100 else round(measured)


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
LinkedHost = Annotated[str | None, BeforeValidator(_linked_host_or_none)]
ErrorType = Annotated[ScriptErrorType | None, BeforeValidator(_script_error_type)]
Milliseconds = Annotated[int | None, BeforeValidator(_milliseconds)]
LayoutShift = Annotated[float | None, BeforeValidator(_shift)]
Label = Annotated[
    str, BeforeValidator(_whole_characters), StringConstraints(max_length=200)
]
Percentage = Annotated[int | None, BeforeValidator(_percentage)]
HttpStatus = Annotated[int | None, BeforeValidator(_status)]
FilePath = Annotated[
    str, BeforeValidator(_path_only), StringConstraints(max_length=500)
]


class WebEvent(BaseModel):
    """What happened on one page; `view_id` ties it to the page view it happened in. A page hidden
    more than once sends a `leave` each time, with the time visible since the last one."""

    id: Identifier
    type: Literal[
        "view", "leave", "link", "download", "form", "action", "rage_click", "error"
    ]
    view_id: Identifier
    timestamp: str = Field(max_length=40, description="ISO8601 timestamp string")
    path: PagePath
    # Of the page load, where the browser reports it: a missing page is a 404.
    status: HttpStatus = None

    referrer_host: HostName = None
    utm_source: Label | None = None
    utm_medium: Label | None = None
    utm_campaign: Label | None = None
    utm_term: Label | None = None
    utm_content: Label | None = None

    visible_ms: Milliseconds = None
    scroll_pct: Percentage = None
    load_ms: Milliseconds = None
    ttfb_ms: Milliseconds = None
    fcp_ms: Milliseconds = None
    lcp_ms: Milliseconds = None
    inp_ms: Milliseconds = None
    cls: LayoutShift = None

    # The name the site gave an action, link, download or form.
    label: Label | None = None
    # A `link`: the host of the other site, never the address.
    link_host: LinkedHost = None
    # A `download`: the file on this site. An `error`: the script it was in, or its host.
    file: FilePath | None = None
    # A `rage_click`: the kind of element, such as `button`.
    element: Label | None = None
    # An `error`: its type and place, never its message.
    error_type: ErrorType = None
    line: int | None = Field(None, ge=0, le=10_000_000)

    @model_validator(mode="after")
    def _an_action_is_named(self) -> WebEvent:
        if self.type == "action" and not self.label:
            raise ValueError("an action needs a label")
        return self


class WebEventBatch(BaseModel):
    """No user id: anyone can post here, and a user's profile gathers every app's events by it."""

    visitor_id: Identifier
    # Whether the browser kept the id. When it did not, every page it opens has another.
    visitor_kept: bool = False
    session_id: Identifier
    # Which definitions the script measured by; it rises when one changes.
    beacon_version: int | None = Field(None, ge=1, le=10_000)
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
