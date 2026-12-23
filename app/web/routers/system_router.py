"""App-level web routes: the dashboard root redirect, the nav app selector and the Prometheus
scrape.

Module-level (not defined inside create_application) so every app instance shares these route
objects, like every other router.
"""

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import RedirectResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST

from app.core.auth import require_auth
from app.core.metrics import get_prometheus_metrics
from app.core.query_params import AppIdForm
from app.services.views.dashboard_view_service import switch_app_response

router = APIRouter()


@router.get("/", name="system.root")
async def root(request: Request) -> RedirectResponse:
    """Redirect to dashboard."""
    return RedirectResponse(
        url=request.app.url_path_for("dashboard.overview.page"), status_code=302
    )


# Only the dashboard nav (apps_dropdown.html) posts here, from an authenticated page.
@router.post(
    "/set-app-context",
    dependencies=[Depends(require_auth)],
    name="system.set_app_context",
)
async def set_app_context(
    request: Request,
    app_id: AppIdForm = "",
    hx_current_url: str = Header("", alias="HX-Current-URL"),
) -> Response:
    """Set the current app context via cookie (used by nav app selector)."""
    return switch_app_response(request, hx_current_url, app_id)


@router.get("/metrics", name="system.metrics")
async def metrics() -> Response:
    """Prometheus metrics endpoint."""
    return Response(content=get_prometheus_metrics(), media_type=CONTENT_TYPE_LATEST)
