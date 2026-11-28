"""GET /health (liveness, monitoring and `make smoke`) and GET /health/ready (the container
healthcheck)."""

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


class ReadinessResponse(BaseModel):
    """200 with "ready" while the database answers, 503 with "unavailable" otherwise."""

    status: Literal["ready", "unavailable"]


class HealthResponse(BaseModel):
    """`status` is "healthy" when the database answers, otherwise "degraded"."""

    status: Literal["healthy", "degraded"]
    timestamp: float
    version: str
    # The commit the running image was built from (`make smoke` checks the deploy is this build).
    build_commit: str | None
    build_timestamp: str | None
    database: DatabaseHealth
    redis: RedisHealth
