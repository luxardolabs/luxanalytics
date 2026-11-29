"""Startup's wait for the database: a database that accepts and never answers fails each try at its
bound, and the start exits 1 after its tries instead of hanging."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

import app.main as main_module


class _Connection:
    def __init__(self, answers: bool) -> None:
        self._answers = answers

    async def execute(self, statement: object) -> None:
        if not self._answers:
            await asyncio.sleep(3600)


class _Engine:
    """The engine as startup's wait sees it: a connection whose SELECT 1 answers, or never does."""

    def __init__(self, answers: bool) -> None:
        self._answers = answers

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Connection]:
        yield _Connection(self._answers)


def _quick_tries(monkeypatch: pytest.MonkeyPatch, answers: bool) -> None:
    monkeypatch.setattr(main_module, "async_engine", _Engine(answers))
    monkeypatch.setattr(main_module, "DB_WAIT_ATTEMPTS", 2, raising=False)
    monkeypatch.setattr(main_module, "DB_CONNECT_ATTEMPT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(main_module, "DB_WAIT_RETRY_SECONDS", 0.0, raising=False)


async def test_a_database_that_never_answers_fails_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _quick_tries(monkeypatch, answers=False)

    with pytest.raises(SystemExit) as exited:
        await asyncio.wait_for(main_module.wait_for_database(), 5)

    assert exited.value.code == 1


async def test_a_database_that_answers_lets_the_start_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _quick_tries(monkeypatch, answers=True)

    await asyncio.wait_for(main_module.wait_for_database(), 5)
