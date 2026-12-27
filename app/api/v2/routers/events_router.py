"""Event ingest (JSON API). HTTP only: authenticate, decode the body, hand it to EventCoreService."""

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_ip import client_ip_from_request
from app.core.dsn_auth import extract_app_from_dsn, verify_project_dsn
from app.core.security import ReplayCheck, verify_hmac_app, verify_hmac_ingest
from app.db.database import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.event_schema import (
    INGEST_OPENAPI,
    AppStatsStateResponse,
    EventResponse,
)
from app.services.core.app_core_service import AppCoreService
from app.services.core.event_core_service import (
    EventCoreService,
    InvalidEventPayload,
    TooManyMetadataEntries,
    WebsiteBusy,
)
from app.utils.v1_errors import OversizedBody

router = APIRouter()

# The refused fields a 422 names: a batch can hold a thousand bad events.
MAX_NAMED_ERRORS = 10
# A path part can be a metadata key, which is the client's and of any length.
MAX_PATH_PART = 64


def _refused_fields(exc: ValidationError) -> str:
    """The refused fields by path and kind (`events.0.name: missing`), never a value sent."""
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    named = [
        f"{'.'.join(str(part)[:MAX_PATH_PART] for part in error['loc']) or 'body'}: {error['type']}"
        for error in errors[:MAX_NAMED_ERRORS]
    ]
    if len(errors) > MAX_NAMED_ERRORS:
        named.append(f"and {len(errors) - MAX_NAMED_ERRORS} more")
    return ", ".join(named)


async def _ingest(
    request: Request, app_id: str, db: AsyncSession
) -> DataResponse[EventResponse]:
    """Decode the body and ingest it. A bad body is the caller's error (400/422), never a 500."""
    # LoggingMiddleware stores the (decompressed) body; read it directly when it did not run.
    body = getattr(request.state, "processed_body", None)
    if body is None:
        body = await request.body()
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as e:
        # ValueError covers bad JSON, a body that is not UTF-8 and an integer over Python's
        # 4300-digit limit; RecursionError a body nested deeper than the decoder recurses. Each is
        # the caller's malformed body.
        raise HTTPException(status_code=400, detail="Invalid JSON") from e

    try:
        result = await EventCoreService(db).ingest(
            app_id, payload, client_ip_from_request(request)
        )
    except TooManyMetadataEntries as e:
        raise OversizedBody(str(e)) from e
    except WebsiteBusy as e:
        raise HTTPException(
            status_code=503, detail=str(e), headers={"Retry-After": "5"}
        ) from e
    except InvalidEventPayload as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValidationError as e:
        raise HTTPException(
            status_code=422, detail=f"Invalid event data: {_refused_fields(e)}"
        ) from e

    return DataResponse(
        data=EventResponse(
            status="success",
            events_received=result.received,
            duplicates=result.received - result.stored,
            message=f"Successfully processed {result.received} analytics events",
        )
    )


@router.post(
    "/",
    response_model=DataResponse[EventResponse],
    openapi_extra=INGEST_OPENAPI,
    name="api.v2.events.create",
)
async def create_events(
    request: Request,
    ingest: ReplayCheck = Depends(verify_hmac_ingest),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> DataResponse[EventResponse]:
    """
    Create analytics events with HMAC signature authentication.
    Supports both single events and batch events. A signed request already stored inside
    its timestamp window is answered 200 and not processed again.
    """
    if ingest.replayed:
        return DataResponse(
            data=EventResponse(
                status="success",
                events_received=0,
                duplicates=0,
                message="Duplicate request ignored",
            )
        )
    return await _ingest(request, ingest.key_id, db)


@router.post(
    "/public",
    response_model=DataResponse[EventResponse],
    openapi_extra=INGEST_OPENAPI,
    name="api.v2.events.create_public",
)
async def create_events_public(
    request: Request,
    app_id: str = Depends(extract_app_from_dsn),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> DataResponse[EventResponse]:
    """
    Create analytics events with DSN-based authentication.
    Legacy endpoint - kept for compatibility.
    """
    return await _ingest(request, app_id, db)


@router.post(
    "/{project_id}",
    response_model=DataResponse[EventResponse],
    openapi_extra=INGEST_OPENAPI,
    name="api.v2.events.create_for_project",
)
async def create_events_by_project_id(
    request: Request,
    app_id: str = Depends(verify_project_dsn),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> DataResponse[EventResponse]:
    """
    Create analytics events using project ID in the URL path (Sentry's DSN pattern):
    PROJECT_ID routes, the PUBLIC_ID in Basic auth authenticates (verify_project_dsn).
    """
    return await _ingest(request, app_id, db)


@router.get(
    "/stats",
    response_model=DataResponse[AppStatsStateResponse],
    name="api.v2.events.stats",
)
async def get_app_stats(
    app_id: str = Depends(verify_hmac_app),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> DataResponse[AppStatsStateResponse]:
    """Get basic analytics stats for the app, and whether it takes events."""
    total_events = await EventCoreService(db).count_events(app_id)
    return DataResponse(
        data=AppStatsStateResponse(
            app_id=app_id,
            total_events=total_events,
            status="active",
            is_active=await AppCoreService(db).takes_events(app_id),
        )
    )
