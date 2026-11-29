"""GET /health/ready, the container healthcheck's route: 2xx only while the database answers, within
a bound, so a stopped or wedged database turns the container unhealthy (fw.compose_app_healthcheck_ready).
"""

import asyncio
import logging

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError

import app.services.core.health_core_service as health_core_service


@pytest.mark.db
async def test_ready_answers_200_while_the_database_answers(
    client: AsyncClient,
) -> None:
    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["database"]["status"] == "healthy"


async def test_ready_answers_503_when_the_database_refuses(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def refused() -> None:
        raise OperationalError(
            "SELECT 1", {}, ConnectionRefusedError("connection refused")
        )

    monkeypatch.setattr(health_core_service, "ping_database", refused)

    with caplog.at_level(logging.WARNING, logger=health_core_service.__name__):
        response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
    assert response.json()["database"]["status"] == "unhealthy"
    assert "Readiness: the database did not answer" in caplog.text


async def test_ready_answers_503_within_its_bound_when_the_database_hangs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def wedged() -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(health_core_service, "ping_database", wedged)
    monkeypatch.setattr(health_core_service, "READY_PING_TIMEOUT_SECONDS", 0.05)

    loop = asyncio.get_running_loop()
    started = loop.time()
    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert loop.time() - started < 5


async def test_ready_is_answered_for_the_probes_own_host(client: AsyncClient) -> None:
    """The emitted probe sends `Host: 127.0.0.1:<port>`, which ALLOWED_HOSTS never lists: the route
    is one of the Host check's health paths, so the check does not refuse it."""
    response = await client.get("/health/ready", headers={"Host": "127.0.0.1:4000"})

    assert response.status_code in {200, 503}
    assert response.text != "Invalid host header"


async def test_liveness_answers_while_the_database_hangs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /health does no I/O: it names the build whatever the database does."""

    async def wedged() -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(health_core_service, "ping_database", wedged)

    response = await asyncio.wait_for(client.get("/health"), 2)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_a_readiness_timeout_never_cancels_the_shared_redis_clients_creation(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness may be the first caller to create the Redis client every request shares: its
    bound cuts its own wait, never the creation, which a cancel would close."""
    created: list[str] = []

    async def answers() -> None:
        return None

    async def slow_creation() -> None:
        try:
            await asyncio.sleep(0.4)
        except asyncio.CancelledError:
            created.append("cancelled")
            raise
        created.append("created")

    monkeypatch.setattr(health_core_service, "ping_database", answers)
    monkeypatch.setattr(health_core_service, "get_redis_client", slow_creation)
    monkeypatch.setattr(health_core_service, "READY_PING_TIMEOUT_SECONDS", 0.1)

    response = await client.get("/health/ready")
    await asyncio.sleep(0.6)

    assert response.status_code == 200
    assert response.json()["redis"]["status"] == "unhealthy"
    assert created == ["created"]


class _HangingRedis:
    async def ping(self) -> None:
        await asyncio.sleep(30)


async def test_readiness_reports_a_hanging_redis_within_its_bound(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis is reported, not gated on, and its PING is bounded like the database's."""

    async def answers() -> None:
        return None

    async def hanging_client() -> _HangingRedis:
        return _HangingRedis()

    monkeypatch.setattr(health_core_service, "ping_database", answers)
    monkeypatch.setattr(health_core_service, "get_redis_client", hanging_client)
    monkeypatch.setattr(health_core_service, "READY_PING_TIMEOUT_SECONDS", 0.2)

    response = await asyncio.wait_for(client.get("/health/ready"), 2)

    assert response.status_code == 200
    assert response.json()["redis"]["status"] == "unhealthy"
