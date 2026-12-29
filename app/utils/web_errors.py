"""What a person gets when the dashboard refuses a request: a page, or a notice when htmx asked.

Two callers: the emitted exception handler (its `web_error` region) and `refuse`, a middleware's own
refusal. A 422 and a 500 are the emitted handler's, from the templates beside these."""

from collections.abc import Mapping

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response


def _wants_page(request: Request) -> bool:
    """A browser going to an address names text/html; its scripts, its images and a client that
    accepts anything do not."""
    return "text/html" in request.headers.get("accept", "").lower()


def _notice(response: Response) -> Response:
    """Shown in the layout's #htmx-error-region (static/js/htmx-error-swap.js), so the list, the
    panel or the form the request aimed at stays as it was."""
    response.headers["HX-Error-Swap"] = "true"
    response.headers["HX-Reswap"] = "none"
    return response


def web_refusal(
    request: Request, status: int, headers: Mapping[str, str] | None = None
) -> Response | None:
    """The page or the notice of a 404 or a 429; None for any other status, and for a client that
    is no browser."""
    templates = getattr(request.app.state, "templates", None)
    if status not in (404, 429) or not isinstance(templates, Jinja2Templates):
        return None
    # A history restore is htmx's too, and replaces the whole page with the answer.
    if "HX-Request" in request.headers and (
        "HX-History-Restore-Request" not in request.headers
    ):
        if status == 404:
            return _notice(
                templates.TemplateResponse(
                    request, "partials/errors/not_found.html", status_code=status
                )
            )
        return _notice(
            templates.TemplateResponse(
                request,
                "partials/errors/too_many_requests.html",
                status_code=status,
                headers=headers,
            )
        )
    if not _wants_page(request):
        return None
    context = {"home_url": request.url_for("system.root").path}
    if status == 404:
        return templates.TemplateResponse(
            request, "pages/errors/404.html", context, status_code=status
        )
    return templates.TemplateResponse(
        request,
        "pages/errors/too_many_requests.html",
        context,
        status_code=status,
        headers=headers,
    )
