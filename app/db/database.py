import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.soft_delete import install_soft_delete

# Re-export Base from models.base for backward compatibility
from app.models.base_model import Base  # noqa: F401

logger = logging.getLogger(__name__)

# Log the pool configuration
logger.info(
    "Creating async engine with pool settings",
    extra={
        "pool_size": settings.DB_POOL_SIZE,
        "max_overflow": settings.DB_POOL_MAX_OVERFLOW,
        "pool_recycle": settings.DB_POOL_RECYCLE,
        "pool_pre_ping": settings.DB_POOL_PRE_PING,
        "database_host": make_url(settings.DATABASE_URL).host,
    },
)

# Async engine with robust connection pooling
async_engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    pool_recycle=settings.DB_POOL_RECYCLE,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_POOL_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_reset_on_return=settings.DB_POOL_RESET_ON_RETURN,
    connect_args={},
    # A failed statement's error must not carry its parameters (event properties, user ids) into
    # the logs.
    hide_parameters=True,
)

# Async session factory; every ORM statement through it hides soft-deleted rows (the emitted
# soft-delete hook): a read that must see them says `include_deleted` on the statement.
AsyncSessionLocal = async_sessionmaker(async_engine, expire_on_commit=False)
install_soft_delete(AsyncSessionLocal)


async def get_db() -> AsyncIterator[AsyncSession]:
    """The REQUEST transaction owner (FastAPI dependency): commits on success, rolls back on error."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def get_db_context() -> AsyncIterator[AsyncSession]:
    """The NON-REQUEST transaction owner (jobs, scripts): commits on clean exit, rolls back on error.

    With get_db, the only two places a transaction is committed (luxarch --playbook db-mutations).
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
