"""GET /health (liveness: the build that is running, for `make smoke` and monitoring) and
GET /health/ready (readiness: database, pool and Redis, for the container healthcheck)."""

from typing import Literal

from pydantic import BaseModel


class PoolStats(BaseModel):
    """Connection-pool counters, present when the engine runs a QueuePool."""

    size: int
    checked_in: int
    checked_out: int
    overflow: int
    total: int
    pool_size_setting: int
    max_overflow_setting: int


class DatabaseHealth(BaseModel):
    status: Literal["healthy", "unhealthy"]
    error: str | None = None
    pool: PoolStats | None


class RedisHealth(BaseModel):
    status: Literal["healthy", "unhealthy", "not configured"]
    error: str | None = None


class LivenessResponse(BaseModel):
    """The process answers, and which build it is: no I/O, so it answers whatever the stores do."""

    status: Literal["ok"]
    version: str
    # The commit the running image was built from (`make smoke` checks the deploy is this build).
    build_commit: str | None
    build_timestamp: str | None


class ReadinessResponse(BaseModel):
    """200 with "ready" while the database answers SELECT 1 within the bound, 503 with
    "unavailable" otherwise. Redis is reported, not gated on: without it the rate limits count in
    memory and the app still serves."""

    status: Literal["ready", "unavailable"]
    database: DatabaseHealth
    redis: RedisHealth
