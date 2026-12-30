"""Alembic migration environment.

The deploy runs `alembic upgrade head`, which opens a connection of its own; a test may hand one over
in config.attributes. Each revision commits by itself and waits only briefly for a lock
(app/db/migration_locks.py), so the build that is serving goes on answering.
"""

import asyncio
import sys
from os.path import abspath, dirname

from sqlalchemy import Connection, pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# Ensure app modules are importable
sys.path.insert(0, dirname(dirname(abspath(__file__))))

# Import all models so they register with Base.metadata
from app.core.config import settings
from app.core.logging_config import configure_logging
from app.db.migration_locks import upgrade_with_short_locks
from app.models import App, DashboardSessionState, Device, Event
from app.models.base_model import Base

# Alembic Config object
config = context.config

# The fleet's one logging setup, for the alembic CLI only. A caller that hands over its connection has
# its own handler installed, and its later lines would read `service=luxanalytics-migrations`.
# fileConfig is never used: it would disable every logger already created (repo.logging_canonical).
if config.attributes.get("connection") is None:
    configure_logging(service="luxanalytics-migrations", version=settings.APP_VERSION)

# The models whose tables autogenerate and db-verify compare: importing them registers each
# table on Base.metadata.
MODELS = (App, DashboardSessionState, Device, Event)
target_metadata = Base.metadata


def _settings_url() -> str:
    """The app's own database URL — used only when no caller supplied one."""
    return settings.DATABASE_URL


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode — generates SQL without connecting."""
    # The caller's URL wins (the test harness and db-verify pass a throwaway DB); alembic.ini
    # carries none, so a bare `alembic upgrade head` falls back to the app's DATABASE_URL.
    url = config.get_main_option("sqlalchemy.url") or _settings_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations using the given connection."""

    def run() -> None:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transaction_per_migration=True,
            compare_type=True,
            compare_server_default=True,
        )
        with context.begin_transaction():
            context.run_migrations()

    upgrade_with_short_locks(connection, run)


async def run_async_migrations() -> None:
    """Run migrations via new async engine (CLI only)."""
    configuration = config.get_section(config.config_ini_section, {})
    # The caller's URL wins (repo.alembic_env_honors_caller_url): env.py runs AFTER the test
    # harness / db-verify set it, so the Config is consulted first and settings only as fallback.
    url = config.get_main_option("sqlalchemy.url") or _settings_url()
    configuration["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Entry point for online migrations.

    If the caller handed over a connection, use it directly.
    Otherwise (CLI invocation), create a new async engine.
    """
    connectable = config.attributes.get("connection", None)

    if connectable is not None:
        do_run_migrations(connectable)
    else:
        asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
