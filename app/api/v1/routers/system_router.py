"""Liveness, readiness and metrics (JSON / scrape). Calls core; never the database directly."""

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST

from app.core.metrics import get_prometheus_metrics
from app.schemas.health_schema import LivenessResponse, ReadinessResponse
from app.services.core.health_core_service import DatabaseNotReady, HealthCoreService

router = APIRouter()


@router.get("/health", response_model=LivenessResponse, name="system.health")
async def health_check() -> LivenessResponse:
    """Liveness: the running build (`make smoke` checks its commit). No I/O."""
    return HealthCoreService().liveness()


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
    name="system.health_ready",
)
async def health_ready() -> ReadinessResponse | JSONResponse:
    """Readiness, for the container healthcheck: 200 while the database answers, else 503; the
    body reports the database, its pool and Redis."""
    try:
        return await HealthCoreService().readiness()
    except DatabaseNotReady as e:
        body = e.report.model_dump() if e.report else {"status": "unavailable"}
        return JSONResponse(body, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)


@router.get("/metrics", name="system.metrics")
async def metrics() -> Response:
    """Prometheus metrics endpoint."""
    return Response(content=get_prometheus_metrics(), media_type=CONTENT_TYPE_LATEST)
