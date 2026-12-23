"""The operational probes, `/health` (liveness) and `/health/ready` (readiness): JSON, and not part of
the versioned API, since the container healthcheck and `make smoke` call them at fixed paths."""

import logging

from fastapi import APIRouter, HTTPException, status

from app.db.database import AsyncSessionLocal
from app.db.db_wait import database_ready
from app.schemas.health_schema import LivenessResponse, ReadinessResponse
from app.services.views.health_view_service import HealthViewService

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("", response_model=LivenessResponse, name="system.health")
async def health_check() -> LivenessResponse:
    """Liveness: the running build (`make smoke` checks its commit). No I/O."""
    return HealthViewService().liveness()


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "The database is not ready"
        }
    },
    name="system.health_ready",
)
async def health_ready() -> ReadinessResponse:
    """Readiness, for the container healthcheck: 200 while the database answers (db-wait's
    database_ready, within 1.5 s), with the pool and Redis reported; else 503 naming the failure
    (pool busy, no answer, unavailable)."""
    ready = await database_ready(AsyncSessionLocal)
    if not ready.ok:
        logger.warning("readiness: %s", ready.reason)
        raise HTTPException(status_code=503, detail=ready.detail)
    return await HealthViewService().readiness()
