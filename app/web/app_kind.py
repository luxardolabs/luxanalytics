"""The kind of the app a page is scoped to, read once per request: the nav and the Journey page
differ for a website."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.models.enum_model import AppKind
from app.services.core.app_core_service import AppCoreService
from app.services.views.dashboard_view_service import cookie_app_id, selected_app_id


async def selected_app_kind(
    request: Request,
    app_id: Annotated[str | None, Depends(selected_app_id)],
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> AppKind | None:
    """The page's app's kind; None for All Apps and for an id no app holds. Left on the request for
    the nav, which every page renders."""
    kind = await AppCoreService(db).kind_of(app_id) if app_id else None
    request.state.app_kind = kind
    return kind


async def cookie_app_kind(
    request: Request, db: Annotated[AsyncSession, Depends(get_db, scope="function")]
) -> AppKind | None:
    """`selected_app_kind` for a page outside the dashboard, which no ?app_id= scopes."""
    return await selected_app_kind(request, cookie_app_id(request), db)
