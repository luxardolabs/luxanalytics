"""Shutdown with a database that stopped answering: the engine's close is bounded, so the stop
finishes inside the container's grace instead of being killed."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import pytest
from fastapi import FastAPI

import app.main as main_module


class _Engine:
    """The app's engine as shutdown sees it: only its close."""

    def __init__(self, dispose: Callable[[], Awaitable[None]]) -> None:
        self.dispose = dispose


async def test_a_database_close_that_hangs_is_bounded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def hangs() -> None:
        await asyncio.sleep(10)

    async def nothing() -> None:
        return None

    monkeypatch.setattr(main_module, "wait_for_database", nothing)
    monkeypatch.setattr(main_module, "run_migrations", nothing)
    monkeypatch.setattr(main_module, "ensure_session_generation", nothing)
    # The suite keeps its tracer and Redis client: only the database close is under test.
    monkeypatch.setattr(main_module, "close_redis_client", nothing)
    monkeypatch.setattr(main_module, "shutdown_tracing", lambda **_: None)
    monkeypatch.setattr(main_module, "async_engine", _Engine(hangs))
    monkeypatch.setattr(
        main_module, "ENGINE_DISPOSE_TIMEOUT_SECONDS", 0.1, raising=False
    )

    loop = asyncio.get_running_loop()
    with caplog.at_level(logging.WARNING, logger=main_module.__name__):
        started = loop.time()
        async with main_module.lifespan(FastAPI()):
            pass
        elapsed = loop.time() - started

    assert elapsed < 5
    assert "Database connections not closed within the shutdown bound" in caplog.text


async def test_a_database_close_that_answers_is_logged_as_closed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def nothing() -> None:
        return None

    monkeypatch.setattr(main_module, "wait_for_database", nothing)
    monkeypatch.setattr(main_module, "run_migrations", nothing)
    monkeypatch.setattr(main_module, "ensure_session_generation", nothing)
    # The suite keeps its tracer and Redis client: only the database close is under test.
    monkeypatch.setattr(main_module, "close_redis_client", nothing)
    monkeypatch.setattr(main_module, "shutdown_tracing", lambda **_: None)
    monkeypatch.setattr(main_module, "async_engine", _Engine(nothing))

    with caplog.at_level(logging.INFO, logger=main_module.__name__):
        async with main_module.lifespan(FastAPI()):
            pass

    assert "Database connections closed" in caplog.text
