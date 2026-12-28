"""The closed value sets the models and events store."""

from enum import StrEnum


class AppKind(StrEnum):
    """What an app is: a mobile app sends events through the SDK, a website through the beacon."""

    MOBILE = "mobile"
    WEB = "web"

    @property
    def is_website(self) -> bool:
        return self is AppKind.WEB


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
