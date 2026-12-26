"""The web beacon's ingest (JSON API). HTTP only: name the site, hand the batch to the service."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_ip import client_ip_from_request
from app.core.site_auth import verify_site
from app.db.database import get_db
from app.schemas.web_event_schema import WebEventBatch
from app.services.core.web_ingest_core_service import WebIngestCoreService

router = APIRouter()


@router.post(
    "/{project_id}/events",
    status_code=status.HTTP_204_NO_CONTENT,
    name="api.v2.web.create_events",
)
async def create_web_events(
    request: Request,
    batch: WebEventBatch,
    app_id: str = Depends(verify_site),
    user_agent: Annotated[str, Header()] = "",
    db: AsyncSession = Depends(get_db, scope="function"),
) -> None:
    """Store a website visitor's page views. Called by the beacon through the site's own domain; the
    `Origin` host must be one of the site's. The answer has no body: the page does not read it."""
    try:
        await WebIngestCoreService(db).ingest(
            app_id, batch, user_agent, client_ip_from_request(request)
        )
    except ValidationError as e:
        # What the event itself refuses: an unreadable timestamp, text Postgres cannot store.
        raise HTTPException(status_code=422, detail="Invalid event data") from e
