"""The Data page (HTMX): retention, stored totals and erasure. HTTP only: every route asks
DataViewService. A person's id travels in a form body, never in a URL, which proxies log."""

import io

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_auth
from app.core.query_params import AppIdForm, PageForm, PersonIdForm, TextFilter
from app.db.database import get_db
from app.services.views.data_view_service import DataViewService
from app.web.app_kind import cookie_app_kind
from app.web.templates import templates

router = APIRouter(dependencies=[Depends(require_auth)])


@router.get(
    "/",
    response_class=HTMLResponse,
    name="data.page",
    dependencies=[Depends(cookie_app_kind)],
)
async def data_page(
    request: Request, db: AsyncSession = Depends(get_db, scope="function")
) -> Response:
    context = await DataViewService(db, request).page_context()
    return templates.TemplateResponse(request, "pages/data/index.html", context)


@router.get("/report", response_class=HTMLResponse, name="data.report")
async def retention_report(
    request: Request,
    days: TextFilter = None,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """What each app holds and how much is past its retention; `days` tries another server setting."""
    return await DataViewService(db, request).report(days)


@router.get("/totals", name="data.totals")
async def download_totals(
    request: Request, db: AsyncSession = Depends(get_db, scope="function")
) -> StreamingResponse:
    """The stored daily totals, as JSON."""
    body, filename = await DataViewService(db, request).totals_json()
    return StreamingResponse(
        io.BytesIO(body),
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.post("/person", response_class=HTMLResponse, name="data.find")
async def find_person(
    request: Request,
    person: PersonIdForm = "",
    app_id: AppIdForm = "",
    page: PageForm = 1,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """What is held under one id. A POST that changes nothing, so the id stays out of the URL."""
    return await DataViewService(db, request).find(person, app_id, page)


@router.post("/person/erase", response_class=HTMLResponse, name="data.erase")
async def erase_person(
    request: Request,
    person: PersonIdForm = "",
    app_id: AppIdForm = "",
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Response:
    """Delete everything held under one id."""
    return await DataViewService(db, request).erase(person, app_id)
