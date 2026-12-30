"""A migration beside the build that is serving: a table it has to wait for stays open to requests.

The deploy migrates while the running build reads and writes. A session that holds the table (a
pg_dump, a long read) makes the migration wait, and every later request for that table queues behind
it, so each wait is short and the migration tries again (app/db/migration_locks.py, alembic/env.py).
"""

import asyncio
import os

import asyncpg
import pytest
from alembic.config import Config
from sqlalchemy.engine import make_url

from alembic import command

BEFORE = "016_visits_and_page_views"
ADDED = (
    "SELECT count(*) FROM information_schema.columns"
    " WHERE table_name = 'visits' AND column_name = 'did'"
)
WAITING = (
    "SELECT count(*) FROM pg_locks WHERE relation = 'visits'::regclass AND NOT granted"
)
# one lock wait of the migration (2 s), with room for a busy machine
READ_ENDS_WITHIN = 8.0


async def _until_waiting(watcher: asyncpg.Connection) -> None:
    for _ in range(600):
        if await watcher.fetchval(WAITING):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the migration never waited for the table")


@pytest.mark.db
async def test_a_migration_waiting_for_a_table_does_not_close_it_to_requests(
    real_commits: None,
) -> None:
    url = make_url(os.environ["DATABASE_URL"])
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    holder, reader = await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    upgrade: asyncio.Task[None] | None = None
    try:
        await asyncio.to_thread(command.downgrade, config, BEFORE)
        held = holder.transaction()
        await held.start()
        await holder.execute("LOCK TABLE visits IN ACCESS SHARE MODE")
        try:
            upgrade = asyncio.create_task(
                asyncio.to_thread(command.upgrade, config, "head")
            )
            await _until_waiting(reader)

            # The holder keeps the table for all of this read.
            await reader.fetchval(
                "SELECT count(*) FROM visits", timeout=READ_ENDS_WITHIN
            )
            assert not upgrade.done()
        finally:
            await held.rollback()

        await upgrade
        assert await reader.fetchval(ADDED) == 1
    finally:
        await holder.close()
        await reader.close()
        if upgrade is not None:
            await asyncio.wait([upgrade])
        await asyncio.to_thread(command.upgrade, config, "head")
