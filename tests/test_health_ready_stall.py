"""Readiness against a database that stops answering mid-connection: every answer comes within the
container probe's 2 s budget, the pool comes back whole, and readiness returns once it answers.

The pooled connection runs through a TCP proxy that holds the server's replies (tests/redis_proxy.py
forwards any TCP service), so the ping is cancelled on a live connection and its cleanup runs."""

import asyncio
import os
import time
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import app.db.database as database
import app.services.core.health_core_service as health_core_service
from app.services.core.health_core_service import DatabaseNotReady, HealthCoreService
from tests.redis_proxy import StallingProxy


def _proxied_engine(proxy: StallingProxy) -> AsyncEngine:
    """The test database's own URL (the harness's guard keys on it); every connection is opened
    through the stalling TCP proxy in front of that same server."""
    url = make_url(os.environ["DATABASE_URL"])

    async def creator() -> Any:
        return await asyncpg.connect(
            host="127.0.0.1",
            port=proxy.port_listening,
            user=url.username,
            password=url.password,
            database=url.database,
        )

    return create_async_engine(
        url,
        async_creator=creator,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=0,
        pool_timeout=2,
    )


def _proxy() -> StallingProxy:
    parts = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    proxy = StallingProxy(parts.hostname or "", parts.port or 5432)
    proxy.start()
    return proxy


async def _probe(results: list[Any]) -> None:
    started = time.monotonic()
    try:
        await asyncio.wait_for(HealthCoreService().ensure_ready(), 15)
        results.append("ready")
    except DatabaseNotReady:
        results.append("unavailable")
    except TimeoutError:
        results.append("HUNG>15s")
    results.append(round(time.monotonic() - started, 2))


async def _run(stall: bool, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    proxy = _proxy()
    engine = _proxied_engine(proxy)
    monkeypatch.setattr(
        database,
        "AsyncSessionLocal",
        async_sessionmaker(engine, expire_on_commit=False),
    )
    monkeypatch.setattr(health_core_service, "READY_PING_TIMEOUT_SECONDS", 0.3)
    out: dict[str, Any] = {}
    pool: Any = engine.pool
    try:
        await HealthCoreService().ensure_ready()  # warm: one pooled connection
        during: list[Any] = []
        if stall:
            proxy.stall()
        for _ in range(4):
            await _probe(during)
        out["during"] = during
        out["checked_out_before_resume"] = pool.checkedout()
        proxy.resume()
        await asyncio.sleep(1.0)
        out["checked_out_after_resume"] = pool.checkedout()
        after: list[Any] = []
        for _ in range(3):
            await _probe(after)
        out["after_resume"] = after
        out["checked_out_end"] = pool.checkedout()
    finally:
        await engine.dispose()
        proxy.stop()
    return out


async def test_a_database_that_answers_is_ready_every_time(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = await _run(False, monkeypatch)
    assert out["during"][0::2] == ["ready"] * 4, out
    assert out["checked_out_end"] == 0, out


async def test_a_stalled_database_answers_unavailable_within_the_probe_budget(
    real_commits: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _run(True, monkeypatch)
    # every probe while stalled answers "unavailable" within the 2 s healthcheck budget
    assert out["during"][0::2] == ["unavailable"] * 4, out
    assert all(d < 2.0 for d in out["during"][1::2]), out
    # once the database answers again the pool is whole and readiness returns
    assert out["checked_out_after_resume"] == 0, out
    assert out["after_resume"][0::2] == ["ready"] * 3, out
