"""Dashboard pages + HTMX partials. HTTP only: each route renders the context its view method builds."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_auth
from app.core.query_params import Hours, Page, PathText, TextFilter, WebQuery
from app.core.route_convertors import KEY_NAME_PARAM, SESSION_ID_PARAM, USER_ID_PARAM
from app.db.database import get_db
from app.models.enum_model import AppKind
from app.services.views.dashboard_view_service import (
    DashboardViewService,
    selected_app_id,
)
from app.services.views.web_view_service import WebViewService
from app.web.app_kind import selected_app_kind
from app.web.templates import templates

router = APIRouter(dependencies=[Depends(require_auth), Depends(selected_app_kind)])


def web_query(query: Annotated[WebQuery, Query()]) -> WebQuery:
    """A model reads the whole query only where it is the one query parameter, so not in a route."""
    return query


@router.get(
    "/apps-dropdown", response_class=HTMLResponse, name="dashboard.apps_dropdown"
)
async def apps_dropdown(
    request: Request, db: AsyncSession = Depends(get_db, scope="function")
) -> Response:
    """Apps dropdown for nav — loaded via HTMX on every page."""
    context = await DashboardViewService(db, request).apps_dropdown_context(request)
    return templates.TemplateResponse(
        request, "partials/dashboard/apps_dropdown.html", context
    )


@router.get("/overview", response_class=HTMLResponse, name="dashboard.overview.page")
async def overview_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).overview_context(app_id, hours)
    return templates.TemplateResponse(request, "pages/dashboard/overview.html", context)


@router.get(
    "/overview/content", response_class=HTMLResponse, name="dashboard.overview.content"
)
async def overview_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).overview_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/overview_content.html", context
    )


@router.get(
    "/overview/timeline",
    response_class=HTMLResponse,
    name="dashboard.overview.timeline",
)
async def overview_timeline(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).timeline_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/timeline_chart.html", context
    )


@router.get(
    "/overview/event-types",
    response_class=HTMLResponse,
    name="dashboard.overview.event_types",
)
async def overview_event_types(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).event_types_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/event_types_chart.html", context
    )


@router.get(
    "/overview/top-screens",
    response_class=HTMLResponse,
    name="dashboard.overview.top_screens",
)
async def overview_top_screens(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).top_screens_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/top_screens_chart.html", context
    )


@router.get("/events", response_class=HTMLResponse, name="dashboard.events.page")
async def events_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    event_name: TextFilter = None,
    search_q: TextFilter = None,
    hours: Hours = 24,
    page: Page = 1,
) -> Response:
    context = await DashboardViewService(db, request).events_context(
        app_id, event_name, hours, page, search_q
    )
    return templates.TemplateResponse(request, "pages/dashboard/events.html", context)


@router.get(
    "/events/content", response_class=HTMLResponse, name="dashboard.events.content"
)
async def events_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    event_name: TextFilter = None,
    search_q: TextFilter = None,
    hours: Hours = 24,
    page: Page = 1,
) -> Response:
    view = DashboardViewService(db, request)
    context = await view.events_context(app_id, event_name, hours, page, search_q)
    return templates.TemplateResponse(
        request,
        "partials/dashboard/events_content.html",
        context,
        headers=view.events_address(app_id, event_name, hours, search_q),
    )


@router.get("/devices", response_class=HTMLResponse, name="dashboard.devices.page")
async def devices_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).devices_context(app_id, hours)
    return templates.TemplateResponse(request, "pages/dashboard/devices.html", context)


@router.get(
    "/devices/content", response_class=HTMLResponse, name="dashboard.devices.content"
)
async def devices_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).devices_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/devices_content.html", context
    )


@router.get("/errors", response_class=HTMLResponse, name="dashboard.errors.page")
async def errors_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).errors_context(app_id, hours)
    return templates.TemplateResponse(request, "pages/dashboard/errors.html", context)


@router.get(
    "/errors/content", response_class=HTMLResponse, name="dashboard.errors.content"
)
async def errors_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).errors_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/errors_content.html", context
    )


@router.get(
    "/performance", response_class=HTMLResponse, name="dashboard.performance.page"
)
async def performance_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).performance_context(app_id, hours)
    return templates.TemplateResponse(
        request, "pages/dashboard/performance.html", context
    )


@router.get(
    "/performance/content",
    response_class=HTMLResponse,
    name="dashboard.performance.content",
)
async def performance_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).performance_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/performance_content.html", context
    )


@router.get("/features", response_class=HTMLResponse, name="dashboard.features.page")
async def features_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).features_context(app_id, hours)
    return templates.TemplateResponse(request, "pages/dashboard/features.html", context)


@router.get(
    "/features/content", response_class=HTMLResponse, name="dashboard.features.content"
)
async def features_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).features_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/features_content.html", context
    )


@router.get("/journey", response_class=HTMLResponse, name="dashboard.journey.page")
async def journey_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
) -> Response:
    context = await DashboardViewService(db, request).journey_context(
        app_id, query, kind
    )
    return templates.TemplateResponse(request, "pages/dashboard/journey.html", context)


@router.get(
    "/journey/content", response_class=HTMLResponse, name="dashboard.journey.content"
)
async def journey_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
) -> Response:
    context = await DashboardViewService(db, request).journey_context(
        app_id, query, kind
    )
    return templates.TemplateResponse(
        request, "partials/dashboard/journey_content.html", context
    )


@router.get("/web", response_class=HTMLResponse, name="dashboard.web.page")
async def web_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
) -> Response:
    """A website's visits."""
    context = await WebViewService(db, request, app_id, query).web_context(kind)
    return templates.TemplateResponse(request, "pages/dashboard/web.html", context)


@router.get("/web/content", response_class=HTMLResponse, name="dashboard.web.content")
async def web_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
) -> Response:
    context = await WebViewService(db, request, app_id, query).web_context(kind)
    return templates.TemplateResponse(
        request, "partials/dashboard/web_content.html", context
    )


@router.get(
    "/web/visits", response_class=HTMLResponse, name="dashboard.web_visits.page"
)
async def web_visits_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
    page: Page = 1,
) -> Response:
    """The visits behind a website's figures."""
    view = WebViewService(db, request, app_id, query)
    context = await view.visits_context(kind, page)
    return templates.TemplateResponse(
        request, "pages/dashboard/web_visits.html", context
    )


@router.get(
    "/web/visits/content",
    response_class=HTMLResponse,
    name="dashboard.web_visits.content",
)
async def web_visits_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    kind: AppKind | None = Depends(selected_app_kind),
    query: WebQuery = Depends(web_query),
    page: Page = 1,
) -> Response:
    view = WebViewService(db, request, app_id, query)
    context = await view.visits_context(kind, page)
    return templates.TemplateResponse(
        request, "partials/dashboard/web_visits_content.html", context
    )


@router.get(
    f"/web/visit/{SESSION_ID_PARAM}",
    response_class=HTMLResponse,
    name="dashboard.web_visits.detail_panel",
)
async def web_visit_panel(
    request: Request,
    session_id: PathText,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
) -> Response:
    """One visit, as a slider panel."""
    view = WebViewService(db, request, app_id, WebQuery())
    context = await view.visit_context(session_id)
    return templates.TemplateResponse(
        request, "partials/dashboard/web_visit_panel.html", context
    )


@router.get("/feedback", response_class=HTMLResponse, name="dashboard.feedback.page")
async def feedback_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).feedback_context(app_id, hours)
    return templates.TemplateResponse(request, "pages/dashboard/feedback.html", context)


@router.get(
    "/feedback/content", response_class=HTMLResponse, name="dashboard.feedback.content"
)
async def feedback_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).feedback_context(app_id, hours)
    return templates.TemplateResponse(
        request, "partials/dashboard/feedback_content.html", context
    )


@router.get("/explorer", response_class=HTMLResponse, name="dashboard.explorer.page")
async def explorer_page(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
    event_name: TextFilter = None,
) -> Response:
    context = await DashboardViewService(db, request).explorer_context(
        app_id, hours, event_name
    )
    return templates.TemplateResponse(request, "pages/dashboard/explorer.html", context)


@router.get(
    "/explorer/content", response_class=HTMLResponse, name="dashboard.explorer.content"
)
async def explorer_content(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
    event_name: TextFilter = None,
) -> Response:
    context = await DashboardViewService(db, request).explorer_context(
        app_id, hours, event_name
    )
    return templates.TemplateResponse(
        request, "partials/dashboard/explorer_content.html", context
    )


@router.get(
    "/events/detail/{event_id}",
    response_class=HTMLResponse,
    name="dashboard.events.detail_panel",
)
async def event_detail_panel(
    request: Request,
    event_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """Event detail slider panel."""
    context = await DashboardViewService(db, request).event_detail_context(event_id)
    return templates.TemplateResponse(
        request, "partials/dashboard/event_detail_panel.html", context
    )


@router.get(
    f"/explorer/key/{KEY_NAME_PARAM}",
    response_class=HTMLResponse,
    name="dashboard.explorer.key_panel",
)
async def key_deep_dive_panel(
    request: Request,
    key_name: PathText,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
    hours: Hours = 24,
) -> Response:
    context = await DashboardViewService(db, request).key_deep_dive_context(
        key_name, app_id, hours
    )
    return templates.TemplateResponse(
        request, "partials/dashboard/key_deep_dive_panel.html", context
    )


@router.get(
    f"/user/{USER_ID_PARAM}",
    response_class=HTMLResponse,
    name="dashboard.users.profile_panel",
)
async def user_profile_panel(
    request: Request,
    user_id: PathText,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
) -> Response:
    """User profile slider panel."""
    context = await DashboardViewService(db, request).user_profile_context(
        user_id, app_id
    )
    return templates.TemplateResponse(
        request, "partials/dashboard/user_profile_panel.html", context
    )


@router.get(
    f"/session/{SESSION_ID_PARAM}",
    response_class=HTMLResponse,
    name="dashboard.sessions.detail_panel",
)
async def session_detail_panel(
    request: Request,
    session_id: PathText,
    db: AsyncSession = Depends(get_db, scope="function"),
    app_id: str | None = Depends(selected_app_id),
) -> Response:
    """Session detail slider panel."""
    context = await DashboardViewService(db, request).session_detail_context(
        session_id, app_id
    )
    return templates.TemplateResponse(
        request, "partials/dashboard/session_detail_panel.html", context
    )
