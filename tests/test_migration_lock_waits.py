"""Migrations beside the build that is serving (app/db/migration_locks.py, alembic/env.py).

The deploy migrates while the running build reads and writes. A session that holds a table (a pg_dump,
a long read) makes the migration wait, and every later request for that table queues behind it, so each
wait is short and tried again; and each revision commits by itself, so the build stores events between
two of them. Each test starts on this worker's database, emptied."""

import asyncio
import os
import time
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy.engine import URL, make_url

from alembic import command


def _config(url: URL) -> Config:
    config = Config("alembic.ini")
    config.set_main_option(
        "sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%")
    )
    return config


def _dsn(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _as_deployed(url: URL, verb: str, revision: str) -> None:
    """What the deploy runs: env.py opens the connection, each revision commits by itself."""
    await asyncio.to_thread(getattr(command, verb), _config(url), revision)


async def _empty(url: URL) -> None:
    conn = await asyncpg.connect(_dsn(url))
    try:
        await conn.execute("DROP SCHEMA public CASCADE")
        await conn.execute("CREATE SCHEMA public")
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def own(real_commits: None) -> AsyncIterator[URL]:
    """This worker's throwaway database, empty; at head again afterwards."""
    url = make_url(os.environ["DATABASE_URL"])
    await _empty(url)
    try:
        yield url
    finally:
        await _empty(url)
        await _as_deployed(url, "upgrade", "head")


@pytest.mark.db
async def test_an_event_stored_during_008_keeps_its_device_context(
    own: URL,
) -> None:
    """The build before 008 writes the six keys to event_metadata only. An insert that queued while 008
    ran must not be accepted and then lose them to 009: refused (the SDK sends again) or kept."""
    await _as_deployed(own, "upgrade", "007_client_event_id")
    writer = await asyncpg.connect(_dsn(own))
    watcher = await asyncpg.connect(_dsn(own))
    task = None
    try:
        await writer.execute(
            "INSERT INTO events (id, app_id, name, timestamp, received_at, event_metadata)"
            " SELECT gen_random_uuid(), 'a', 'seed', now(), now(), '{\"locale\": \"en\"}'"
            " FROM generate_series(1, 100000)"
        )
        task = asyncio.ensure_future(
            _as_deployed(own, "upgrade", "009_drop_event_metadata")
        )
        for _ in range(3000):
            if await watcher.fetchval(
                "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                " WHERE c.relname = 'events' AND l.mode = 'AccessExclusiveLock' AND l.granted"
            ):
                break
            await asyncio.sleep(0.005)
        else:
            raise AssertionError("008 never held events")
        stored = True
        try:
            await writer.execute(
                "INSERT INTO events (id, app_id, name, timestamp, received_at, event_metadata)"
                " VALUES (gen_random_uuid(), 'a', 'live', now(), now(), '{\"locale\": \"fr\"}')"
            )
        except asyncpg.UndefinedColumnError:
            stored = False
        await task
        rows = await watcher.fetch("SELECT locale FROM events WHERE name = 'live'")
        assert not stored or [r["locale"] for r in rows] == ["fr"]
    finally:
        await writer.close()
        await watcher.close()
        if task is not None:
            await asyncio.wait([task])


@pytest.mark.db
@pytest.mark.parametrize(
    ("before", "table"),
    [
        pytest.param("016_visits_and_page_views", "visits", id="017"),
        pytest.param("011_dashboard_session_state", "apps", id="012"),
        pytest.param("012_drop_chain_only_defaults", "apps", id="013"),
        pytest.param("013_apps_live_unique_keys", "apps", id="014"),
        pytest.param("014_app_kind_and_hosts", "apps", id="015"),
    ],
)
async def test_a_waiting_migration_holds_a_read_up_for_one_short_wait(
    own: URL, before: str, table: str
) -> None:
    """The holder keeps the table for all of the read, so only the migration giving up lets it in."""
    await _as_deployed(own, "upgrade", before)
    holder = await asyncpg.connect(_dsn(own))
    watcher = await asyncpg.connect(_dsn(own))
    reader = await asyncpg.connect(_dsn(own))
    task = None
    try:
        held = holder.transaction()
        await held.start()
        await holder.execute(f"LOCK TABLE {table} IN ACCESS SHARE MODE")
        try:
            task = asyncio.ensure_future(_as_deployed(own, "upgrade", "head"))
            for _ in range(2000):
                if await watcher.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted"
                    f" AND relation = '{table}'::regclass"
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("never waited")
            began = time.monotonic()
            await reader.fetchval(f"SELECT count(*) FROM {table}")
            waited = time.monotonic() - began
        finally:
            await held.rollback()
        await task
        assert waited < 3.5
    finally:
        for c in (holder, watcher, reader):
            await c.close()
        if task is not None:
            await asyncio.wait([task])


@pytest.mark.db
async def test_the_whole_chain_with_data_and_back(own: URL) -> None:
    await _as_deployed(own, "upgrade", "001_baseline")
    conn = await asyncpg.connect(_dsn(own))
    try:
        for app in ("a", "b"):
            await conn.execute(
                "INSERT INTO events (id, app_id, name, timestamp, received_at, event_metadata)"
                " VALUES (gen_random_uuid(), $1, 'e', now(), now(),"
                ' \'{"device_id": "d", "locale": "en", "screen": "home"}\')',
                app,
            )
        await _as_deployed(own, "upgrade", "head")
        seen = await conn.fetch(
            "SELECT app_id, device_id, locale, properties->>'screen' AS s FROM events ORDER BY 1"
        )
        assert [tuple(r) for r in seen] == [
            ("a", "d", "en", "home"),
            ("b", "d", "en", "home"),
        ]
        assert await conn.fetchval("SELECT count(*) FROM devices") == 2
        await asyncio.to_thread(command.check, _config(own))
        await _as_deployed(own, "downgrade", "001_baseline")
        back = await conn.fetch(
            "SELECT event_metadata->>'locale' AS l, event_metadata->>'screen' AS s FROM events"
        )
        assert [tuple(r) for r in back] == [("en", "home")] * 2
        await _as_deployed(own, "downgrade", "base")
        await _as_deployed(own, "upgrade", "head")
    finally:
        await conn.close()
