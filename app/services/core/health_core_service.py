"""HealthCoreService — liveness (the running build, no I/O) and readiness (database, pool and Redis,
each bounded), the route the container healthcheck probes."""

import asyncio
import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.redis_client import get_redis_client
from app.core.telemetry import create_service_span, record_exception_in_span
from app.crud.health_crud import ping_database, pool_counters
from app.schemas.health_schema import (
    DatabaseHealth,
    LivenessResponse,
    PoolStats,
    ReadinessResponse,
    RedisHealth,
)

logger = logging.getLogger(__name__)

# Under the probe's own 2 s budget (scripts/healthcheck.py), so a wedged database answers "not
# ready" instead of timing the probe out.
READY_PING_TIMEOUT_SECONDS = 1.5

# A ping past the bound is cancelled, and cancelling it closes its connection: asyncpg's close runs
# shielded, with a timeout of its own. That cleanup finishes here, off the answer, so the bound holds
# for the whole reply; the set keeps each task referenced until it ends.
_abandoned_pings: set[asyncio.Task[None]] = set()
_redis_client_creations: set[asyncio.Task[Redis | None]] = set()


class DatabaseNotReady(Exception):
    """The database did not answer SELECT 1 within READY_PING_TIMEOUT_SECONDS. From readiness() it
    carries the whole report, which the route answers with a 503."""

    def __init__(self, report: ReadinessResponse | None = None) -> None:
        super().__init__(
            "the database did not answer SELECT 1 within the readiness bound"
        )
        self.report = report


def _reap_abandoned_ping(ping: asyncio.Task[None]) -> None:
    _abandoned_pings.discard(ping)
    if not ping.cancelled() and ping.exception() is not None:
        logger.warning(
            "Readiness: an abandoned database ping ended with an error",
            extra={"error_type": type(ping.exception()).__name__},
        )


def _abandon(ping: asyncio.Task[None]) -> None:
    """Leave a ping to end on its own: cancelled if still running, held until it ends, and its
    outcome collected by the reaper (a finished task's callback runs on the next loop turn)."""
    if not ping.done():
        ping.cancel()
    _abandoned_pings.add(ping)
    ping.add_done_callback(_reap_abandoned_ping)


async def _bounded_ping() -> None:
    """SELECT 1, answered within READY_PING_TIMEOUT_SECONDS: past it, TimeoutError, and the ping's
    connection cleanup goes on without holding the answer."""
    ping = asyncio.create_task(ping_database())
    try:
        done, _ = await asyncio.wait({ping}, timeout=READY_PING_TIMEOUT_SECONDS)
    except BaseException:
        # The request was cancelled (a client that went away): the ping is left, finished or not,
        # and the reaper collects its outcome either way.
        _abandon(ping)
        raise
    if not done:
        _abandon(ping)
        raise TimeoutError(
            "the database did not answer SELECT 1 within the readiness bound"
        )
    await ping  # its result, or its error


class HealthCoreService:
    async def ensure_ready(self) -> None:
        """Return when the database answers SELECT 1 within the bound; raise DatabaseNotReady."""
        with create_service_span("HealthCoreService", "ensure_ready"):
            try:
                await _bounded_ping()
            except (SQLAlchemyError, OSError, TimeoutError) as e:
                record_exception_in_span(e)
                logger.warning(
                    "Readiness: the database did not answer",
                    extra={"error_type": type(e).__name__},
                )
                raise DatabaseNotReady from e

    async def readiness(self) -> ReadinessResponse:
        """The database check, with Redis's checked alongside it (each bounded) and the pool
        counters. Returns the report while the database answers; raises DatabaseNotReady carrying
        it when the database does not."""
        with create_service_span("HealthCoreService", "readiness"):
            redis_check = asyncio.create_task(self._redis_health())
            pool = _pool_stats()
            try:
                await self.ensure_ready()
            except DatabaseNotReady as e:
                record_exception_in_span(e)
                cause = e.__cause__
                database = DatabaseHealth(
                    status="unhealthy",
                    error=(str(cause) or type(cause).__name__) if cause else str(e),
                    pool=pool,
                )
                report = ReadinessResponse(
                    status="unavailable", database=database, redis=await redis_check
                )
                raise DatabaseNotReady(report) from e
            except BaseException as e:
                record_exception_in_span(e)
                redis_check.cancel()
                raise
            return ReadinessResponse(
                status="ready",
                database=DatabaseHealth(status="healthy", pool=pool),
                redis=await redis_check,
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
