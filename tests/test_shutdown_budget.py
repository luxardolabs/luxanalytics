"""A stop with every store wedged fits docker's grace: the request drain, then the lifespan's database
close, Redis close (draining pending HMAC replay marks) and trace flush, each at its full bound."""

import asyncio
import time
from collections.abc import Awaitable, Callable

import pytest
from fastapi import FastAPI

import app.main as main_module
from app.core.redis_client import REPLAY_CLOSE_DRAIN_SECONDS
from app.server_main import REQUEST_DRAIN_SECONDS

DOCKER_STOP_GRACE_SECONDS = 10.0


class _Engine:
    """The app's engine as shutdown sees it: only its close."""

    def __init__(self, dispose: Callable[[], Awaitable[None]]) -> None:
        self.dispose = dispose


async def _nothing() -> None:
    return None


async def _frozen() -> None:
    await asyncio.sleep(3600)


async def _redis_close_at_its_drain_bound() -> None:
    """A Redis that stopped answering with replay marks pending: the close waits its whole drain."""
    await asyncio.sleep(REPLAY_CLOSE_DRAIN_SECONDS)


def _collector_that_never_answers(timeout_millis: int = 5000) -> None:
    """The trace flush returns at the bound it is given (shutdown_tracing's default is 5000),
    however the collector behaves."""
    time.sleep(timeout_millis / 1000)


async def test_a_stop_with_every_store_wedged_fits_the_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "wait_for_database", _nothing)
    monkeypatch.setattr(main_module, "run_migrations", _nothing)
    monkeypatch.setattr(main_module, "ensure_session_generation", _nothing)
    monkeypatch.setattr(main_module, "async_engine", _Engine(_frozen))
    monkeypatch.setattr(
        main_module, "close_redis_client", _redis_close_at_its_drain_bound
    )
    monkeypatch.setattr(main_module, "shutdown_tracing", _collector_that_never_answers)

    loop = asyncio.get_running_loop()
    async with main_module.lifespan(FastAPI()):
        started = loop.time()
    lifespan = loop.time() - started

    assert REQUEST_DRAIN_SECONDS + lifespan < DOCKER_STOP_GRACE_SECONDS, (
        f"drain {REQUEST_DRAIN_SECONDS} s + lifespan shutdown {lifespan:.2f} s"
    )
