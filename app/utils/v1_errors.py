"""The error answers of /api/v1, in the shapes its released clients (the iOS SDK) already receive, and
the models its OpenAPI document gives them. /api/v2 is answered by the emitted handler, in the one
error model; so are the web routes' 422 and 500 (a page or a partial), and app.utils.web_errors
answers their 404 and 429."""

import json
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.rate_limiter import AppRateLimitExceeded
from app.utils.exception_handlers import http_exception_handler
from app.utils.web_errors import web_refusal

V2_PREFIX = "/api/v2"
CLIENT_CLOSED_REQUEST = 499


class OversizedBody(HTTPException):
    """An ingest body refused for its size after it was read, answered as the middleware answers
    one: raised, never returned, because a signed request that returns is marked as stored."""

    def __init__(self, message: str) -> None:
        super().__init__(status_code=413, detail=message)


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


def _below_root(scope: Scope) -> str:
    """The path below the app's root path (a mount's own `root_path` also holds the mount's)."""
    path = str(scope.get("path") or "")
    root = scope.get("app_root_path", scope.get("root_path"))
    if not root:
        return path
    return "/" + path.removeprefix(str(root)).lstrip("/")


def _is_v2(scope: Scope) -> bool:
    """A path of the second API version."""
    path = _below_root(scope)
    return path == V2_PREFIX or path.startswith(f"{V2_PREFIX}/")


def _is_released_api(scope: Scope) -> bool:
    """An `/api` path of any version but the second."""
    path = _below_root(scope)
    return (path == "/api" or path.startswith("/api/")) and not _is_v2(scope)


async def refuse(
    request: Request,
    status_code: int,
    message: str,
    headers: dict[str, str] | None = None,
) -> Response:
    """A refusal answered from a middleware, where a raised HTTPException reaches no exception
    handler. `/api/v2` gets the one error model; off the API a browser gets a page or a notice;
    anything else `{"error": message}` with a limit's wait beside it as `retry_after`, or no body
    when the client has gone."""
    if _is_v2(request.scope):
        return await http_exception_handler(
            request,
            HTTPException(status_code=status_code, detail=message, headers=headers),
        )
    if status_code == CLIENT_CLOSED_REQUEST:
        return Response(status_code=status_code)
    if not _is_released_api(request.scope):
        web = web_refusal(request, status_code, headers)
        if web is not None:
            return web
    body: dict[str, object] = {"error": message}
    if headers and "Retry-After" in headers:
        body["retry_after"] = int(headers["Retry-After"])
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def v1_error(exc: Exception, response: Response) -> Response | None:
    """The error body /api/v1 released, from the answer the emitted handler built (its `frozen_error`
    region): FastAPI's `detail`, a limit's or an oversized body's `error`, or a 500 with no `errors`
    list. None leaves an answer that carries no body as built."""
    if not response.body:
        return None
    body: dict[str, Any]
    if isinstance(exc, RequestValidationError):
        body = {"detail": jsonable_encoder(exc.errors())}
    elif isinstance(exc, AppRateLimitExceeded):
        body = {"error": exc.error}
        if "Retry-After" in response.headers:
            body["retry_after"] = int(response.headers["Retry-After"])
    elif isinstance(exc, OversizedBody):
        body = {"error": exc.detail}
    elif isinstance(exc, HTTPException):
        body = {"detail": exc.detail}
    else:
        body = json.loads(bytes(response.body))
        del body["errors"]
    return JSONResponse(status_code=response.status_code, content=body)


_PAST_THE_GUARDS = "luxanalytics.past_the_guards"


class PastTheGuards:
    """Just inside the Host and cross-site guards: marks a request they let through, so
    PlainGuardRefusals can tell their refusal from an answer of the app's."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope[_PAST_THE_GUARDS] = True
        await self.app(scope, receive, send)


class PlainGuardRefusals:
    """Outside the Host and cross-site guards: on /api/v1 their refusal is the plain text its
    released clients receive, where the guards write the one error model on every API path."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_released_api(scope):
            await self.app(scope, receive, send)
            return
        start: Message = {}

        async def plain(message: Message) -> None:
            if message["type"] == "http.response.start":
                kind = MutableHeaders(raw=list(message["headers"])).get("content-type")
                if not scope.get(_PAST_THE_GUARDS) and kind == "application/json":
                    start.update(message)  # sent with the body, whose length it states
                    return
            if not start:  # the app's own answer, or a guard's redirect
                await send(message)
            else:
                text = json.loads(message["body"])["message"].encode()
                headers = MutableHeaders(raw=list(start["headers"]))
                headers["content-type"] = "text/plain; charset=utf-8"
                headers["content-length"] = str(len(text))
                await send({**start, "headers": headers.raw})
                await send({"type": "http.response.body", "body": text})

        await self.app(scope, receive, plain)
