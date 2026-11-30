"""An engine stand-in for the emitted db-wait's readiness ping: `connect()` answers, refuses, or hangs,
so the readiness route's behaviour is driven through its engine and never through the asset's
internals."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import cast

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine


class _SyncEngine:
    pool = None  # no QueuePool: database_ready never reads a busy pool here


class _Connection:
    def __init__(self, on_execute: Callable[[], object]) -> None:
        self._on_execute = on_execute

    async def execute(self, statement: object) -> None:
        result = self._on_execute()
        if asyncio.iscoroutine(result):
            await result


class FakeEngine:
    url = make_url("postgresql+asyncpg://app:secret@db:5432/app")
    sync_engine = _SyncEngine()

    def __init__(self, on_execute: Callable[[], object]) -> None:
        self._on_execute = on_execute

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Connection]:
        yield _Connection(self._on_execute)


def engine(on_execute: Callable[[], object]) -> AsyncEngine:
    return cast(AsyncEngine, FakeEngine(on_execute))


def answers() -> AsyncEngine:
    return engine(lambda: None)


def refuses(error: BaseException) -> AsyncEngine:
    def raise_it() -> None:
        raise error

    return engine(raise_it)


def hangs() -> AsyncEngine:
    return engine(lambda: asyncio.sleep(30))
