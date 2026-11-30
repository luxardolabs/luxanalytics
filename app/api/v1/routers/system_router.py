"""Liveness, readiness and metrics (JSON / scrape). Calls core; the database only through the
emitted db-wait's readiness ping."""

import logging

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST

from app.core.metrics import get_prometheus_metrics
from app.db.database import async_engine
from app.db.db_wait import database_ready
from app.schemas.health_schema import LivenessResponse, ReadinessResponse
from app.services.core.health_core_service import HealthCoreService

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health", response_model=LivenessResponse, name="system.health")
async def health_check() -> LivenessResponse:
    """Liveness: the running build (`make smoke` checks its commit). No I/O."""
    return HealthCoreService().liveness()


@router.get(
    "/health/ready",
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
    ready = await database_ready(async_engine)
    if not ready.ok:
        logger.warning("readiness: %s", ready.reason)
        raise HTTPException(status_code=503, detail=ready.detail)
    return await HealthCoreService().readiness()


@router.get("/metrics", name="system.metrics")
async def metrics() -> Response:
    """Prometheus metrics endpoint."""
    return Response(content=get_prometheus_metrics(), media_type=CONTENT_TYPE_LATEST)
