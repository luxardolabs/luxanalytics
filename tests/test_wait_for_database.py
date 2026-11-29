"""Startup's wait for the database: a database that is slow to answer still lets the start go on, and
one that accepts and never answers fails the start at the wait's deadline instead of hanging."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

import app.main as main_module


class _Connection:
    def __init__(self, answer_after: float | None) -> None:
        self._answer_after = answer_after

    async def execute(self, statement: object) -> None:
        await asyncio.sleep(3600 if self._answer_after is None else self._answer_after)


class _Engine:
    """The engine as startup's wait sees it: SELECT 1 answers after a delay, or never."""

    def __init__(self, answer_after: float | None) -> None:
        self._answer_after = answer_after

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Connection]:
        yield _Connection(self._answer_after)


def _short_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_module, "DB_WAIT_DEADLINE_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(main_module, "DB_CONNECT_ATTEMPT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(main_module, "DB_WAIT_RETRY_SECONDS", 0.0, raising=False)


async def test_a_database_that_never_answers_fails_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "async_engine", _Engine(answer_after=None))
    _short_deadline(monkeypatch)

    with pytest.raises(SystemExit) as exited:
        await asyncio.wait_for(main_module.wait_for_database(), 5)

    assert exited.value.code == 1


async def test_a_database_that_answers_lets_the_start_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "async_engine", _Engine(answer_after=0.0))
    _short_deadline(monkeypatch)

    await asyncio.wait_for(main_module.wait_for_database(), 5)


async def test_a_database_answering_in_6_s_starts_with_the_shipped_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow but alive database (6 s to answer each connect) is ready on the first try."""
    monkeypatch.setattr(main_module, "async_engine", _Engine(answer_after=6.0))

    await asyncio.wait_for(main_module.wait_for_database(), 15)
