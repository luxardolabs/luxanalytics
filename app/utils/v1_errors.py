"""The error answers of /api/v1, in the shapes its released clients (the iOS SDK) already receive, and
the models its OpenAPI document gives them. Every other path is answered by the emitted handler: the
one error model on /api/v2, a page or partial on the web routes."""

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler as fastapi_http_handler,
)
from fastapi.exception_handlers import (
    request_validation_exception_handler as fastapi_validation_handler,
)
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.core.rate_limiter import AppRateLimitExceeded
from app.utils.exception_handlers import (
    general_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)

V1_PREFIX = "/api/v1/"


class V1Detail(BaseModel):
    """A refused request: the reason, or for a refused event each field's error."""

    detail: str | list[dict[str, Any]]


class V1Refusal(BaseModel):
    """A body that cannot be read, or a limit reached (`retry_after` in seconds)."""

    error: str
    retry_after: int | None = None


V1_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    "4XX": {"model": V1Detail | V1Refusal, "description": "Client error"},
}


def _path(request: Request) -> str:
    """The path below the app's root path."""
    path = str(request.scope.get("path") or "")
    return path.removeprefix(str(request.scope.get("root_path") or ""))


def is_v1(request: Request) -> bool:
    """A path of the first API version."""
    return _path(request).startswith(V1_PREFIX)


async def refuse(
    request: Request,
    status_code: int,
    message: str,
    headers: dict[str, str] | None = None,
) -> Response:
    """A refusal answered from a middleware, where a raised HTTPException reaches no exception
    handler. `/api/v2` gets the one error model; v1 and the web routes `{"error": message}`, with a
    limit's wait beside it as `retry_after`."""
    if _path(request).startswith("/api/") and not is_v1(request):
        return await http_exception_handler(
            request,
            HTTPException(status_code=status_code, detail=message, headers=headers),
        )
    body: dict[str, object] = {"error": message}
    if headers and "Retry-After" in headers:
        body["retry_after"] = int(headers["Retry-After"])
    return JSONResponse(status_code=status_code, content=body, headers=headers)


async def _http_error(request: Request, exc: Exception) -> Response:
    if not isinstance(exc, HTTPException):
        raise exc
    if not is_v1(request):
        return await http_exception_handler(request, exc)
    if isinstance(exc, AppRateLimitExceeded):
        return await refuse(
            request, exc.status_code, exc.error, dict(exc.headers or {})
        )
    return await fastapi_http_handler(request, exc)


async def _validation_error(request: Request, exc: Exception) -> Response:
    if not isinstance(exc, RequestValidationError):
        raise exc
    if not is_v1(request):
        return await validation_exception_handler(request, exc)
    return await fastapi_validation_handler(request, exc)


async def _unexpected_error(request: Request, exc: Exception) -> Response:
    """v1's 500 has no `errors` list; the emitted handler logs and answers both versions."""
    response = await general_exception_handler(request, exc)
    if not is_v1(request):
        return response
    body = json.loads(bytes(response.body))
    del body["errors"]
    headers = {k: v for k, v in response.headers.items() if k != "content-length"}
    return JSONResponse(status_code=response.status_code, content=body, headers=headers)


def install_v1_errors(app: FastAPI) -> None:
    """After install_error_handlers, whose handlers these hand every path but v1's to."""
    app.add_exception_handler(Exception, _unexpected_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
