"""HealthViewService: the probe routes' seam to HealthCoreService."""

from app.schemas.health_schema import LivenessResponse, ReadinessResponse
from app.services.core.health_core_service import HealthCoreService


class HealthViewService:
    def __init__(self) -> None:
        self.core = HealthCoreService()

    def liveness(self) -> LivenessResponse:
        """The running build."""
        return self.core.liveness()

    async def readiness(self) -> ReadinessResponse:
        """The ready report: the pool counters and Redis's answer."""
        return await self.core.readiness()
