"""A readiness request cancelled mid-wait (a client that went away): the ping it started is
collected whatever its outcome, so asyncio never reports an exception nobody retrieved."""

import asyncio
import gc

import pytest

import app.services.core.health_core_service as health_core_service
from app.services.core.health_core_service import DatabaseNotReady, HealthCoreService


async def _cancelled_after_the_ping_ends(
    ping_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """The loop's reports and the request's outcome, when the request is cancelled after its ping
    finished but before the request resumed."""
    seen: list[str] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: seen.append(str(ctx.get("message"))))

    async def ping() -> None:
        if ping_fails:
            raise OSError("connection reset")

    monkeypatch.setattr(health_core_service, "ping_database", ping)
    try:
        request = asyncio.create_task(HealthCoreService().ensure_ready())
        await asyncio.sleep(0)  # the request starts its ping and waits
        await asyncio.sleep(0)  # the ping runs and ends; the request is woken
        request.cancel()  # the client went away before the request resumed
        try:
            await request
        except asyncio.CancelledError:
            seen.append("request cancelled")
        except DatabaseNotReady:
            seen.append("request not ready")
        del request
        for _ in range(3):
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    return seen


async def test_a_cancelled_request_whose_ping_succeeded_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = await _cancelled_after_the_ping_ends(False, monkeypatch)

    assert seen == ["request cancelled"]


async def test_a_cancelled_request_whose_ping_failed_leaves_no_unretrieved_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = await _cancelled_after_the_ping_ends(True, monkeypatch)

    assert seen == ["request cancelled"]
