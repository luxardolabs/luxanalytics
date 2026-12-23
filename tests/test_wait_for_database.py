"""Startup's wait for the database is the emitted db-wait, first in the lifespan: a database that is
slow to answer still lets the start go on, one that accepts and never answers fails the start at the
deadline (DatabaseWaitError, which uvicorn turns into exit 3) without overrunning it, and nothing
else in the startup runs before the wait has returned."""

import asyncio

import pytest
from fastapi import FastAPI

import app.main as main_module
from app.db.database import AsyncSessionLocal
from app.db.db_wait import DatabaseWaitError, wait_for_database
from tests import fake_db_engine


async def test_a_database_that_never_answers_fails_the_start_at_its_deadline() -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(DatabaseWaitError):
        await wait_for_database(
            fake_db_engine.hangs(), deadline=0.3, interval=0.0, per_try=0.05
        )

    # the tries are abandoned at their bound: no shielded close holds the start past its deadline
    assert loop.time() - started < 1.0


async def test_a_database_answering_in_6_s_starts_with_the_shipped_bounds() -> None:
    """A slow but alive database (6 s to answer each connect) is ready on the first try."""
    await asyncio.wait_for(wait_for_database(fake_db_engine.answers(after=6.0)), 15)


async def test_the_lifespan_waits_on_the_apps_sessions_before_any_other_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def wait(sessions: object) -> None:
        order.append("wait")
        assert sessions is AsyncSessionLocal
        raise DatabaseWaitError("the database did not answer within 120s")

    async def session_generation() -> None:
        order.append("session generation")

    monkeypatch.setattr(main_module, "wait_for_database", wait)
    monkeypatch.setattr(main_module, "ensure_session_generation", session_generation)

    with pytest.raises(DatabaseWaitError):
        async with main_module.lifespan(FastAPI()):
            pass

    assert order == ["wait"]


def test_the_app_never_migrates_itself() -> None:
    """The deploy migrates (PROD_MIGRATE / DEV_MIGRATE), never the start: app.main has no
    migration step (repo.migrations_run_at_deploy)."""
    assert not hasattr(main_module, "run_migrations")
    assert "alembic" not in {
        getattr(value, "__module__", "").split(".")[0]
        for value in vars(main_module).values()
    }
