"""A readiness request cancelled mid-wait (a client that went away): the ping it started is
collected whatever its outcome, so asyncio never reports an exception nobody retrieved. The ping is
the emitted db-wait's (database_ready), on the route's session factory; the next probe replaces the cancelled
request's ping, as it does in production."""

import asyncio
import gc
import sys

import pytest
from fastapi import HTTPException

from app.db.db_wait import database_ready
from app.web.routers.health_router import health_ready
from tests import fake_db_engine


async def _cancelled_after_the_ping_ends(
    sessions: fake_db_engine.Sessions, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """The loop's reports and the request's outcome, when the request is cancelled after its ping
    finished but before the request resumed."""
    seen: list[str] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: seen.append(str(ctx.get("message"))))
    monkeypatch.setattr(
        sys.modules[health_ready.__module__], "AsyncSessionLocal", sessions
    )
    try:
        request = asyncio.create_task(health_ready())
        await asyncio.sleep(0)  # the request starts its ping and waits
        await asyncio.sleep(0)  # the ping runs and ends; the request is woken
        request.cancel()  # the client went away before the request resumed
        try:
            await request
        except asyncio.CancelledError:
            seen.append("request cancelled")
        except HTTPException:
            seen.append("request not ready")
        del request
        await database_ready(
            sessions
        )  # the next probe: its ping replaces the cancelled one's
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    return seen


async def test_a_cancelled_request_whose_ping_succeeded_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = await _cancelled_after_the_ping_ends(fake_db_engine.answers(), monkeypatch)

    assert seen == ["request cancelled"]


async def test_a_cancelled_request_whose_ping_failed_leaves_no_unretrieved_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions = fake_db_engine.refuses(OSError("connection reset"))

    seen = await _cancelled_after_the_ping_ends(sessions, monkeypatch)

    assert seen == ["request cancelled"]
