"""A session factory stand-in for the emitted db-wait: a factory bound to an engine, as the app's is,
whose session answers, refuses, or hangs, so the readiness route and the startup wait are driven
through the factory they are handed and never through the asset's internals."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class _SyncEngine:
    pool = None  # no QueuePool: database_ready never reads a busy pool here


class _Engine:
    url = make_url("postgresql+asyncpg://app:secret@db:5432/app")
    sync_engine = _SyncEngine()


class _Connection:
    def __init__(self, on_execute: Callable[[], object]) -> None:
        self._on_execute = on_execute

    async def execute(self, statement: object) -> None:
        result = self._on_execute()
        if asyncio.iscoroutine(result):
            await result


class _Session:
    def __init__(self, on_execute: Callable[[], object]) -> None:
        self._on_execute = on_execute

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def connection(self) -> _Connection:
        return _Connection(self._on_execute)


class _FakeSessions:
    def __init__(self, on_execute: Callable[[], object]) -> None:
        self.kw: dict[str, Any] = {"bind": _Engine()}
        self._on_execute = on_execute

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[_Session]:
        yield _Session(self._on_execute)


Sessions = async_sessionmaker[AsyncSession]


def sessions(on_execute: Callable[[], object]) -> Sessions:
    return cast(Sessions, _FakeSessions(on_execute))


def answers(after: float = 0.0) -> Sessions:
    return sessions(lambda: asyncio.sleep(after) if after else None)


def refuses(error: BaseException) -> Sessions:
    def raise_it() -> None:
        raise error

    return sessions(raise_it)


def hangs() -> Sessions:
    return sessions(lambda: asyncio.sleep(3600))
