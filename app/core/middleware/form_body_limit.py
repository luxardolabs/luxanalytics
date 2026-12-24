"""The size limit of a web request's body: a form of the dashboard, never the ingest API's.

FastAPI parses a form before it runs a route's dependencies, the sign-in check included, and the
parser walks every byte. So the body is counted here, before routing, and refused with a 413 past
FORM_BODY_MAX_BYTES. The API routes have MAX_REQUEST_SIZE (nginx, and the inflate limit).
"""

import logging

from fastapi import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utils.v1_errors import CLIENT_CLOSED_REQUEST, refuse

logger = logging.getLogger(__name__)

# Far above any form here: its longest field is an app's description.
FORM_BODY_MAX_BYTES = 64 * 1024
FORM_TOO_LARGE = (
    f"The form is too large: at most {FORM_BODY_MAX_BYTES // 1024} KB in all"
)


async def _refusal(request: Request) -> Response:
    """The 413. An htmx form gets it as a notice in the page's error region (HX-Reswap: none, the
    emitted htmx-error-swap), so what was typed stays in the form."""
    if request.headers.get("hx-request") != "true":
        return await refuse(request, 413, FORM_TOO_LARGE)
    response: Response = request.app.state.templates.TemplateResponse(
        request,
        "partials/errors/too_large.html",
        {"message": FORM_TOO_LARGE},
        status_code=413,
    )
    response.headers["HX-Error-Swap"] = "true"
    response.headers["HX-Reswap"] = "none"
    return response


class FormBodyLimitMiddleware:
    """Reads a web request's body up to the limit, then hands it on whole; refuses a longer one."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] in ("GET", "HEAD", "OPTIONS")
            or scope["path"].startswith("/api/")
        ):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        declared = request.headers.get("content-length", "")
        too_large = declared.isdecimal() and int(declared) > FORM_BODY_MAX_BYTES
        body = b""
        more = not too_large
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                # Nobody reads the answer; the middlewares outside this one need there to be one.
                gone = await refuse(
                    request, CLIENT_CLOSED_REQUEST, "Client closed request"
                )
                await gone(scope, receive, send)
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > FORM_BODY_MAX_BYTES:
                too_large, more = True, False
        if too_large:
            logger.warning(
                "Form body too large", extra={"max_size": FORM_BODY_MAX_BYTES}
            )
            await (await _refusal(request))(scope, receive, send)
            return

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)
