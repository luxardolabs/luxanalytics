"""Which website a beacon post belongs to. A page can keep no secret, so nothing here proves who
sent it: the project names the site, and the browser's Origin must be one of the site's own hosts."""

import logging
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.models.enum_model import AppKind
from app.services.core.app_core_service import AppCoreService

logger = logging.getLogger(__name__)


def origin_host(origin: str | None) -> str | None:
    """The host an Origin header names; None when it names none."""
    try:
        return urlsplit(origin or "").hostname
    except ValueError:
        logger.debug("Unreadable Origin header")
        return None


async def verify_site(
    project_id: str,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    origin: Annotated[str | None, Header()] = None,
) -> str:
    """The app_id of the active website `project_id` names, for a page on one of its hosts."""
    # Postgres text cannot hold a NUL: a project id with one names no project.
    app = (
        None
        if "\x00" in project_id
        else await AppCoreService(db).get_app_by_project_id(project_id)
    )
    if app is None or app.kind != AppKind.WEB:
        raise HTTPException(status_code=404, detail="Invalid project")
    if origin_host(origin) not in app.allowed_hosts:
        logger.warning(
            "Web batch refused: its Origin is not one of the site's hosts",
            extra={"app_id": app.app_id},
        )
        raise HTTPException(status_code=403, detail="Origin not allowed")
    return app.app_id
