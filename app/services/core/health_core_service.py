"""HealthCoreService — liveness (the running build, no I/O) and the readiness report (pool and Redis,
bounded); the database decision is the route's, through the emitted db-wait's database_ready."""

import asyncio
import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis_client import get_redis_client
from app.core.telemetry import create_service_span, record_exception_in_span
from app.crud.health_crud import pool_counters
from app.schemas.health_schema import (
    DatabaseHealth,
    LivenessResponse,
    PoolStats,
    ReadinessResponse,
    RedisHealth,
)

logger = logging.getLogger(__name__)

# Redis's PING bound, under the probe's own 2 s budget (scripts/healthcheck.py). The database's
# bound is the db-wait asset's READY_TIMEOUT_SECONDS (1.5 s).
READY_PING_TIMEOUT_SECONDS = 1.5

_redis_client_creations: set[asyncio.Task[Redis | None]] = set()


class HealthCoreService:
    async def readiness(self) -> ReadinessResponse:
        """The ready report, once the route's db-wait ping has answered: the pool counters and
        Redis's PING (bounded; reported, never gated on)."""
        with create_service_span("HealthCoreService", "readiness"):
            return ReadinessResponse(
                status="ready",
                database=DatabaseHealth(status="healthy", pool=_pool_stats()),
                redis=await self._redis_health(),
            )

    def liveness(self) -> LivenessResponse:
        """The running build, from settings only."""
        with create_service_span("HealthCoreService", "liveness"):
            return LivenessResponse(
                status="ok",
                version=settings.APP_VERSION,
                build_commit=settings.BUILD_COMMIT,
                build_timestamp=settings.BUILD_TIMESTAMP,
            )

    async def _redis_health(self) -> RedisHealth:
        """Redis's answer to PING within READY_PING_TIMEOUT_SECONDS."""
        with create_service_span("HealthCoreService", "redis_health"):
            try:
                async with asyncio.timeout(READY_PING_TIMEOUT_SECONDS):
                    redis_client = await asyncio.shield(_shared_redis_client())
                    if redis_client:
                        await redis_client.ping()
                        return RedisHealth(status="healthy")
            except (RedisError, OSError, TimeoutError) as e:
                record_exception_in_span(e)
                return RedisHealth(status="unhealthy", error=str(e) or type(e).__name__)
            if settings.REDIS_URL:
                # Configured, but the client could not be created: the rate limits are counting
                # per process, in memory.
                return RedisHealth(
                    status="unhealthy",
                    error="REDIS_URL is set but the Redis client could not connect",
                )
            return RedisHealth(status="not configured")


def _shared_redis_client() -> asyncio.Task[Redis | None]:
    """The shared client's creation as a task of its own, held until it ends: readiness waits on it
    through a shield, so its bound never cancels a creation every other request shares (a cancelled
    creation closes the client it was making)."""
    creation = asyncio.create_task(get_redis_client())
    _redis_client_creations.add(creation)
    creation.add_done_callback(_redis_client_creations.discard)
    return creation


def _pool_stats() -> PoolStats | None:
    counters = pool_counters()
    if counters is None:
        return None
    size, checked_in, checked_out, overflow = counters
    return PoolStats(
        size=size,
        checked_in=checked_in,
        checked_out=checked_out,
        overflow=overflow,
        total=checked_in + checked_out,
        pool_size_setting=settings.DB_POOL_SIZE,
        max_overflow_setting=settings.DB_POOL_MAX_OVERFLOW,
    )
