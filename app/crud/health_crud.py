"""The database pool's counters for the readiness report. The readiness ping itself is the emitted
db-wait's database_ready, called by the route (fw.compose_app_healthcheck_ready)."""

from sqlalchemy.pool import QueuePool

from app.db.database import async_engine


def pool_counters() -> tuple[int, int, int, int] | None:
    """(size, checked_in, checked_out, overflow), when the engine runs a QueuePool.

    The async engine's AsyncAdaptedQueuePool is one; another pool class has no counters.
    """
    pool = async_engine.pool
    if not isinstance(pool, QueuePool):
        return None
    return pool.size(), pool.checkedin(), pool.checkedout(), pool.overflow()
