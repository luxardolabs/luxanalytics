"""HealthCoreService — the liveness report (database reachability + pool counters, Redis) and the
readiness check the container healthcheck probes."""

import asyncio
import logging
import time

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.redis_client import get_redis_client
from app.core.telemetry import create_service_span, record_exception_in_span
from app.crud.health_crud import ping_database, pool_counters
from app.schemas.health_schema import (
    DatabaseHealth,
    HealthResponse,
    PoolStats,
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


class DatabaseNotReady(Exception):
    """The database did not answer SELECT 1 within READY_PING_TIMEOUT_SECONDS."""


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

    async def report(self) -> HealthResponse:
        """`status` is "healthy" when the database answers, otherwise "degraded"."""
        with create_service_span("HealthCoreService", "report"):
            counters = pool_counters()
            pool = None
            if counters is not None:
                size, checked_in, checked_out, overflow = counters
                pool = PoolStats(
                    size=size,
                    checked_in=checked_in,
                    checked_out=checked_out,
                    overflow=overflow,
                    total=checked_in + checked_out,
                    pool_size_setting=settings.DB_POOL_SIZE,
                    max_overflow_setting=settings.DB_POOL_MAX_OVERFLOW,
                )

            database = DatabaseHealth(status="healthy", pool=pool)
            try:
                await ping_database()
            except (SQLAlchemyError, OSError) as e:
                record_exception_in_span(e)
                database = DatabaseHealth(status="unhealthy", error=str(e), pool=pool)

            redis = RedisHealth(status="healthy")
            try:
                redis_client = await get_redis_client()
                if redis_client:
                    await redis_client.ping()
                elif settings.REDIS_URL:
                    # Configured, but the client could not be created: the rate limits are
                    # counting per process, in memory.
                    redis = RedisHealth(
                        status="unhealthy",
                        error="REDIS_URL is set but the Redis client could not connect",
                    )
                else:
                    redis = RedisHealth(status="not configured")
            except (RedisError, OSError) as e:
                record_exception_in_span(e)
                redis = RedisHealth(status="unhealthy", error=str(e))

            return HealthResponse(
                status="healthy" if database.status == "healthy" else "degraded",
                timestamp=time.time(),
                version=settings.APP_VERSION,
                build_commit=settings.BUILD_COMMIT,
                build_timestamp=settings.BUILD_TIMESTAMP,
                database=database,
                redis=redis,
            )
