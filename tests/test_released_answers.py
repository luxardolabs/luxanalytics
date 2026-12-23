"""/api/v1 and the probes answer what release 2026.12.0 answers, on the paths and refusals outside the
routes too; /api/v2 is no weaker than v1."""

import base64
import hashlib
import hmac
import json
import sys
import time
import zlib

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.main import create_application
from app.models.app_model import App
from tests import fake_db_engine

pytestmark = pytest.mark.db

EVENT = {"name": "screen_view", "timestamp": "2026-10-06T12:00:00Z"}
EVIL = {"Origin": "https://evil.example"}


def _dsn(app: App) -> dict[str, str]:
    token = base64.b64encode(f"{app.public_id}:".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _signed(body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"test-only-hmac-secret", body + timestamp.encode(), hashlib.sha256
    ).hexdigest()
    return {
        "X-Key-ID": "test_app",
        "X-Timestamp": timestamp,
        "X-HMAC-Signature": signature,
    }


# --- v1 compatibility ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/api/v1/events/public", "/api/v1/stats/overview"])
async def test_v1_refused_host_answers_as_released(
    client: AsyncClient, path: str
) -> None:
    r = await client.get(path, headers={"Host": "evil.example"})
    assert r.status_code == 400
    assert (r.headers["content-type"], r.text) == (
        "text/plain; charset=utf-8",
        "Invalid host header",
    )


@pytest.mark.parametrize("path", ["/api/v1/stats/overview", "/api/v1/events"])
async def test_v1_cross_site_refusal_answers_as_released(
    client: AsyncClient, path: str
) -> None:
    r = await client.post(path, headers=EVIL)
    assert r.status_code == 403
    assert (r.headers["content-type"], r.text) == (
        "text/plain; charset=utf-8",
        "Cross-site request refused",
    )


async def test_control_web_refusals_answer_as_released(client: AsyncClient) -> None:
    r = await client.get("/login", headers={"Host": "evil.example"})
    assert (r.status_code, r.text) == (400, "Invalid host header")
    r = await client.post("/login", data={}, headers=EVIL)
    assert (r.status_code, r.text) == (403, "Cross-site request refused")


@pytest.mark.parametrize("path", ["/api/v1", "/api/v1/", "/api/v1/nope", "/api/"])
async def test_v1_not_found_answers_as_released(client: AsyncClient, path: str) -> None:
    r = await client.get(path)
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})


@pytest.mark.parametrize("accept", ["*/*", "application/json"])
async def test_v1_method_not_allowed_answers_as_released(
    client: AsyncClient, accept: str
) -> None:
    r = await client.get("/api/v1/events/public", headers={"Accept": accept})
    assert (r.status_code, r.json()) == (405, {"detail": "Method Not Allowed"})
    assert r.headers["allow"] == "POST"


async def test_v1_bomb_answers_as_released(client: AsyncClient) -> None:
    bomb = zlib.compress(b"0" * (settings.MAX_REQUEST_SIZE + 10))
    r = await client.post(
        "/api/v1/events/public", content=bomb, headers={"Content-Encoding": "deflate"}
    )
    assert (r.status_code, r.json()) == (413, {"error": "Decompressed body too large"})


@pytest.mark.parametrize("path", ["/api/v2", "/api/v2/nope"])
async def test_v2_refusals_are_the_one_error_model(
    client: AsyncClient, path: str
) -> None:
    missing = await client.get(path)
    host = await client.get(path, headers={"Host": "evil.example"})
    cross_site = await client.post(path, headers=EVIL)
    codes = [(r.status_code, r.json()["error"]) for r in (missing, host, cross_site)]
    assert codes == [(404, "NOT_FOUND"), (400, "BAD_REQUEST"), (403, "FORBIDDEN")]


# --- /health/ready ------------------------------------------------------------------------------


@pytest.mark.parametrize("accept", ["*/*", "application/json"])
async def test_not_ready_answers_as_released(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, accept: str
) -> None:
    refused = OperationalError("SELECT 1", {}, ConnectionRefusedError("refused"))
    monkeypatch.setattr(
        sys.modules["app.web.routers.health_router"],
        "AsyncSessionLocal",
        fake_db_engine.refuses(refused),
    )
    r = await client.get("/health/ready", headers={"Accept": accept})
    assert (r.status_code, r.json()) == (503, {"detail": "Database unavailable"})


# --- v2 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["v1", "v2"])
@pytest.mark.parametrize(
    "metadata",
    [
        '{"k\\ud800": 1}',
        '{"k\\ud800": "x"}',
        '{"k\\u0000": 1}',
        '{"plain": 1}',
        '{"plain": "\\ud800"}',
    ],
)
async def test_a_bad_metadata_entry_is_the_callers_error(
    sample_app: App, version: str, metadata: str
) -> None:
    body = (
        f'{{"name": "a", "timestamp": "2026-10-06T12:00:00Z", "metadata": {metadata}}}'
    )
    transport = ASGITransport(app=create_application(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://localhost") as client:
        r = await client.post(
            f"/api/{version}/events/{sample_app.project_id}",
            content=body.encode(),
            headers=_dsn(sample_app),
        )
    assert r.status_code == 422, r.text


async def test_v2_other_apps_and_bad_credentials_are_refused(
    client: AsyncClient, sample_app: App
) -> None:
    for version in ("v1", "v2"):
        base = f"/api/{version}/events"
        wrong = {"Authorization": "Basic " + base64.b64encode(b"nope:").decode()}
        statuses = [
            (
                await client.post(
                    f"{base}/{sample_app.project_id}", json=EVENT, headers=h
                )
            ).status_code
            for h in ({}, wrong, {"Authorization": "Bearer x"})
        ]
        assert statuses == [401, 401, 401]
        r = await client.get(f"/api/{version}/stats/overview")
        assert r.status_code == 303
        r = await client.get(f"/api/{version}/events/stats", headers=_dsn(sample_app))
        assert r.status_code == 422
        for sneaky in (
            f"/API/{version}/stats/overview",
            f"//api/{version}/stats/overview",
            f"/api/{version}/stats/overview/",
            f"/api%2F{version}/stats/overview",
            f"/api/{version}/events/../stats/overview",
        ):
            r = await client.get(sneaky)
            assert r.status_code in {303, 307, 404}, (sneaky, r.status_code)


async def test_a_signed_request_replayed_across_versions_is_stored_once(
    client: AsyncClient, real_commits: None
) -> None:
    body = json.dumps({**EVENT, "name": f"replay-{time.time()}"}).encode()
    headers = _signed(body)
    for first, second in (("v1", "v2"), ("v2", "v1")):
        a = (
            await client.post(f"/api/{first}/events/", content=body, headers=headers)
        ).json()
        b = (
            await client.post(f"/api/{second}/events/", content=body, headers=headers)
        ).json()
        assert b.get("data", b)["message"] == "Duplicate request ignored", (a, b)


async def test_v2_spends_the_same_budgets_as_v1(
    client: AsyncClient, sample_app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DEVICE_RATE_LIMIT_EVENTS", 2)
    device = f"dev-{time.time()}"
    event = {**EVENT, "metadata": {"device_id": device}}
    headers = {**_dsn(sample_app), "X-Forwarded-For": "198.51.100.77"}

    async def post(version: str, body: object) -> int:
        r = await client.post(
            f"/api/{version}/events/{sample_app.project_id}", json=body, headers=headers
        )
        return r.status_code

    assert await post("v2", [event] * 3) == 429  # refused: spends nothing
    assert await post("v2", [{**event, "name": ""}]) == 422  # invalid: spends nothing
    assert await post("v1", event) == 200
    assert await post("v2", event) == 200
    assert await post("v1", event) == 429
    assert await post("v2", event) == 429


async def test_v2_cross_site_exemption_is_ingest_only(
    client: AsyncClient, sample_app: App
) -> None:
    for version in ("v1", "v2"):
        r = await client.post(
            f"/api/{version}/events/{sample_app.project_id}",
            json=EVENT,
            headers={**_dsn(sample_app), **EVIL},
        )
        assert r.status_code == 200
        r = await client.post(f"/api/{version}/stats/overview", headers=EVIL)
        assert r.status_code == 403
