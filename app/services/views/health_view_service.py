"""HealthViewService: the probe routes' answers, assembled from the running build and the stores'
report."""

from app.core.config import settings
from app.core.telemetry import create_service_span
from app.schemas.health_schema import LivenessResponse, ReadinessResponse
from app.services.core.health_core_service import HealthCoreService


class HealthViewService:
    def __init__(self) -> None:
        self.core = HealthCoreService()

    def liveness(self) -> LivenessResponse:
        """The running build, from settings only: no I/O."""
        with create_service_span("HealthViewService", "liveness"):
            return LivenessResponse(
                status="ok",
                version=settings.APP_VERSION,
                build_commit=settings.BUILD_COMMIT,
                build_timestamp=settings.BUILD_TIMESTAMP,
            )

    async def readiness(self) -> ReadinessResponse:
        """The ready report, asked for once the database has answered."""
        with create_service_span("HealthViewService", "readiness"):
            database, redis = await self.core.stores()
            return ReadinessResponse(status="ready", database=database, redis=redis)
