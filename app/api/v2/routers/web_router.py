"""The web beacon's ingest (JSON API). HTTP only: name the site, hand the batch to the service."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.site_auth import SitePost, origin_host, verify_site
from app.db.database import get_db
from app.schemas.web_event_schema import (
    WEB_BODY_MAX_BYTES,
    WEB_OPENAPI,
    WebEventBatch,
)
from app.services.core.event_core_service import WebsiteBusy
from app.services.core.web_ingest_core_service import WebIngestCoreService

router = APIRouter()


@router.post(
    "/{project_id}/events",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=WEB_OPENAPI,
    name="api.v2.web.create_events",
)
async def create_web_events(
    request: Request,
    site: SitePost = Depends(verify_site),
    user_agent: Annotated[str, Header()] = "",
    origin: Annotated[str | None, Header()] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> None:
    """Store a website visitor's page views and what they did there. Called by the beacon through the site's own domain; the
    `Origin` host must be one of the site's. The site's own server may send it with the website's DSN (its key as the Basic
    user name) and the visitor's address in `X-Visitor-Address`, which is then believed. The answer has no body: the page does not read it."""
    body = await request.body()
    if len(body) > WEB_BODY_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Request body too large")
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as e:
        raise HTTPException(status_code=400, detail="Invalid JSON") from e
    try:
        await WebIngestCoreService(db).ingest(
            site.app_id,
            WebEventBatch.model_validate(payload),
            origin_host(origin) or "",
            user_agent,
            site.client_ip,
        )
    except WebsiteBusy as e:
        raise HTTPException(
            status_code=503, detail=str(e), headers={"Retry-After": "5"}
        ) from e
    except ValidationError as e:
        raise HTTPException(status_code=422, detail="Invalid event data") from e
