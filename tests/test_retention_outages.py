"""Retention and erasure when the database goes away, on the real process, and across migration 015."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import app.jobs.retention_job as job
from app.core.config import settings
from app.db.database import async_engine, get_db_context
from app.models.event_model import Event

pytestmark = pytest.mark.db


def _event(app_id: str, days: float = 0, **fields: Any) -> Event:
    at = datetime.now(UTC) - timedelta(days=days)
    return Event(
        app_id=app_id,
        name=fields.pop("name", "tap"),
        timestamp=at,
        received_at=at,
        **fields,
    )


async def test_an_erase_whose_connection_is_cut_names_no_one(
    real_commits: None,
    span_exporter: InMemorySpanExporter,
    dashboard_client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with get_db_context() as db:
        db.add(_event("a", user_id="secret-person"))
    formatter = logging.Formatter()
    with caplog.at_level(logging.DEBUG):
        async with get_db_context() as holder:
            await holder.execute(text("LOCK TABLE events IN ACCESS EXCLUSIVE MODE"))
            task = asyncio.create_task(
                dashboard_client.post(
                    "/data/person/erase", data={"person": "secret-person"}
                )
            )
            await asyncio.sleep(1)
            cut = await holder.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            assert cut.scalars().all() == [True]
            try:
                answer = (await task).text
            except Exception as e:
                answer = repr(e)
    ours = [r for r in caplog.records if not r.name.startswith(("asyncio", "httpx"))]
    logged = "".join(str(r.__dict__) + formatter.format(r) for r in ours)
    spans = "".join(s.to_json() for s in span_exporter.get_finished_spans())
    assert "ConnectionDoesNotExist" in logged or "terminat" in logged
    assert "ErasureCoreService.erase" in spans
    for where in (answer, logged, spans):
        assert "secret-person" not in where


async def _finishes_a_pass() -> bool:
    try:
        return await job.run_pass() is not None
    except SQLAlchemyError, OSError:
        return False


@pytest.mark.parametrize("silent", ["never", "at the first query", "at the commit"])
async def test_a_silent_step_gives_its_connection_up(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, silent: str
) -> None:
    """never is the control."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    monkeypatch.setattr(job, "STEP_SECONDS", 2)
    async with get_db_context() as db:
        db.add_all([_event("a", 40, device_id="d"), _event("a", 45, device_id="d")])
    transports: list[Any] = []
    steps = 0

    @asynccontextmanager
    async def context() -> AsyncIterator[AsyncSession]:
        nonlocal steps
        steps += 1
        mine = steps == 2
        async with get_db_context() as session:
            raw = await (await session.connection()).get_raw_connection()
            assert raw.driver_connection is not None
            transport = raw.driver_connection._transport
            if mine and silent == "at the first query":
                transports.append(transport)
                transport.pause_reading()
            yield session
            if mine and silent == "at the commit":
                transports.append(transport)
                transport.pause_reading()

    monkeypatch.setattr(job, "get_db_context", context)
    done = [await _finishes_a_pass()]
    if silent != "never":
        for transport in transports:
            transport.resume_reading()
        await asyncio.sleep(0.5)
        done.append(await _finishes_a_pass())
    status = async_engine.pool.status()
    async with get_db_context() as db:
        assert (await db.execute(select(func.count(Event.id)))).scalar_one() == 0
        totals = await db.execute(
            text("SELECT day, events FROM daily_totals ORDER BY day")
        )
        assert [row.events for row in totals] == [1, 1]
    assert "Checked out connections: 0" in status
    assert done == ([True] if silent == "never" else [False, True])


def test_the_real_process_purges_and_names_no_one(real_commits: None) -> None:
    import asyncpg
    from sqlalchemy.engine import make_url

    import tests.test_server_process as process

    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
    dsn = url.render_as_string(hide_password=False)

    async def run(*statements: str) -> Any:
        connection = await asyncpg.connect(dsn)
        try:
            for statement in statements:
                result = await connection.fetch(statement)
            return result
        finally:
            await connection.close()

    asyncio.run(
        run(
            "INSERT INTO events (id, app_id, name, timestamp, received_at, user_id, device_id,"
            " properties) SELECT gen_random_uuid(), 'a', 'screen_viewed', now(),"
            " now() - make_interval(days => n), 'secret-person', 'secret-device',"
            " CASE n % 3 WHEN 0 THEN '[1]'::jsonb WHEN 1 THEN 'null'::jsonb"
            ' ELSE \'{"screen": {"a": 1}}\'::jsonb END FROM generate_series(1, 60) n',
            "INSERT INTO devices (app_id, device_id, first_seen, last_seen)"
            " VALUES ('a', 'secret-device', now(), now() - interval '90 days')",
        )
    )
    serve = process._SERVE
    first = "import app.jobs.retention_job as job\njob.FIRST_PASS_SECONDS = 1\n"
    process._SERVE = first + serve
    try:
        env = {"EVENT_RETENTION_DAYS": "30"}
        with process._server(env, "Retention pass finished") as server:
            log = server.log
    finally:
        process._SERVE = serve
    left = asyncio.run(run("SELECT count(*) AS n FROM events"))[0]["n"]
    days = asyncio.run(run("SELECT count(*) AS n FROM daily_totals"))[0]["n"]
    devices = asyncio.run(run("SELECT count(*) AS n FROM devices"))[0]["n"]
    assert (left + days, devices) == (60, 0)
    assert left in {30, 31}
    assert "secret" not in log


def test_the_migration_goes_down_and_up_over_data(real_commits: None) -> None:
    import asyncpg
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    from alembic import command

    url = make_url(os.environ["DATABASE_URL"])
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)

    async def one(statement: str) -> Any:
        connection = await asyncpg.connect(dsn)
        try:
            return await connection.fetchval(statement)
        finally:
            await connection.close()

    asyncio.run(
        one(
            "INSERT INTO events (id, app_id, name, timestamp, received_at)"
            " VALUES (gen_random_uuid(), 'a', 'tap', now(), now() - interval '40 days')"
        )
    )
    asyncio.run(
        one(
            "INSERT INTO apps (id, public_id, project_id, app_id, name, kind, allowed_hosts,"
            " is_active, created_at, updated_at, retention_days, app_metadata)"
            " VALUES (gen_random_uuid(), 'p', '1', 'a', 'a', 'mobile', '{}', true, now(), now(), 0, '{}')"
        )
    )
    asyncio.run(
        one("INSERT INTO daily_totals VALUES ('a', '2025-01-01', 1, 1, 1, '[]', now())")
    )
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
    command.downgrade(config, "013_apps_live_unique_keys")
    try:
        assert asyncio.run(one("SELECT to_regclass('daily_totals')::text")) is None
        assert asyncio.run(one("SELECT count(*) FROM events")) == 1
    finally:
        command.upgrade(config, "head")
    assert (
        asyncio.run(one("SELECT count(*) FROM apps WHERE retention_days IS NULL")) == 1
    )
    assert asyncio.run(one("SELECT count(*) FROM events")) == 1
    assert asyncio.run(one("SELECT count(*) FROM daily_totals")) == 0
