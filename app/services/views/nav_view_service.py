"""NavViewService: what the top bar and the layout read beside the page links: where the app selector
loads from, and the sign-in page. The links themselves are navigation_view_service.py's.

Every page extends layouts/base.html, so the shared templates instance injects it into each render
(`nav_context`, a context processor in app/web/templates.py).
"""

from typing import Any

from fastapi import Request

from app.core.telemetry import create_service_span


class NavViewService:
    def __init__(self, request: Request) -> None:
        self._request = request

    def _path(self, route: str) -> str:
        return str(self._request.app.url_path_for(route))

    def context(self) -> dict[str, Any]:
        with create_service_span("NavViewService", "context"):
            return {
                "nav": {
                    "apps_dropdown": self._path("dashboard.apps_dropdown"),
                    # app.js sends an htmx 401 here (read from the body's data-login-url)
                    "login": self._path("auth.login_page"),
                }
            }


def nav_context(request: Request) -> dict[str, Any]:
    """The templates' context processor: Starlette calls it with the request on every render."""
    return NavViewService(request).context()
