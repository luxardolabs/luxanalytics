"""GET /health/ready, the container healthcheck's route: 2xx only while the database answers, within
a bound, so a stopped or wedged database turns the container unhealthy (fw.compose_app_healthcheck_ready).
The database's answer is the emitted db-wait's database_ready on the route's session factory; these tests hand
the route a factory that answers, refuses or hangs.
"""

import asyncio
import logging
import sys

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError

import app.services.core.health_core_service as health_core_service
from tests import fake_db_engine

ROUTER = "app.web.routers.health_router"


@pytest.mark.db
async def test_ready_answers_200_while_the_database_answers(
    client: AsyncClient, real_commits: None
) -> None:
    # db-wait pings on its own pooled connection, as the container probe does: outside the
    # test's rolled-back transaction (`real_commits`); SELECT 1 writes nothing.
    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert response.json()["database"]["status"] == "healthy"


async def test_ready_answers_503_when_the_database_refuses(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    refused = OperationalError(
        "SELECT 1", {}, ConnectionRefusedError("connection refused")
    )
    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.refuses(refused)
    )

    with caplog.at_level(logging.WARNING, logger=ROUTER):
        response = await client.get("/health/ready")

    assert response.status_code == 503
    # the asset's public detail, never the driver's message
    assert response.json() == {"detail": "Database unavailable"}
    assert "connection refused" not in response.text
    # the reason, for the log
    assert "readiness: ConnectionRefusedError: connection refused" in caplog.text


async def test_ready_answers_503_within_its_bound_when_the_database_hangs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.hangs()
    )

    loop = asyncio.get_running_loop()
    started = loop.time()
    response = await client.get("/health/ready")

    assert response.status_code == 503
    # under the container probe's own 2 s budget (db-wait's READY_TIMEOUT_SECONDS is 1.5 s)
    assert loop.time() - started < 2.0
    assert response.json() == {"detail": "Database did not answer"}


async def test_ready_is_answered_for_the_probes_own_host(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The emitted probe sends `Host: 127.0.0.1:<port>`, which ALLOWED_HOSTS never lists: the route
    is one of the Host check's health paths, so the check does not refuse it."""
    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.answers()
    )

    response = await client.get("/health/ready", headers={"Host": "127.0.0.1:4000"})

    assert response.status_code in {200, 503}
    assert response.text != "Invalid host header"


async def test_liveness_answers_while_the_database_hangs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /health does no I/O: it names the build whatever the database does."""
    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.hangs()
    )

    response = await asyncio.wait_for(client.get("/health"), 2)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_a_readiness_timeout_never_cancels_the_shared_redis_clients_creation(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness may be the first caller to create the Redis client every request shares: its
    bound cuts its own wait, never the creation, which a cancel would close."""
    created: list[str] = []

    async def slow_creation() -> None:
        try:
            await asyncio.sleep(0.4)
        except asyncio.CancelledError:
            created.append("cancelled")
            raise
        created.append("created")

    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.answers()
    )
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

    async def hanging_client() -> _HangingRedis:
        return _HangingRedis()

    monkeypatch.setattr(
        sys.modules[ROUTER], "AsyncSessionLocal", fake_db_engine.answers()
    )
    monkeypatch.setattr(health_core_service, "get_redis_client", hanging_client)
    monkeypatch.setattr(health_core_service, "READY_PING_TIMEOUT_SECONDS", 0.2)

    response = await asyncio.wait_for(client.get("/health/ready"), 2)

    assert response.status_code == 200
    assert response.json()["redis"]["status"] == "unhealthy"


@pytest.mark.db
async def test_readiness_reports_no_negative_pool_overflow(
    client: AsyncClient, real_commits: None
) -> None:
    """QueuePool.overflow() counts up from -pool_size."""
    pool = (await client.get("/health/ready")).json()["database"]["pool"]

    assert pool["overflow"] >= 0
