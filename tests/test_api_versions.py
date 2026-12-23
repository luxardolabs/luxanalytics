"""Both API versions are served side by side: /api/v1 answers the bodies its released clients (the iOS
SDK) receive, /api/v2 the envelope and the one error model, over the same events."""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core import rate_limiter
from app.core.config import settings
from app.main import create_application
from app.models.app_model import App

pytestmark = pytest.mark.db

EVENT = {"name": "screen_view", "timestamp": "2026-10-06T12:00:00Z"}


def _dsn(app: App) -> dict[str, str]:
    token = base64.b64encode(f"{app.public_id}:".encode()).decode()
    return {"Authorization": f"Basic {token}"}


async def _post(
    client: AsyncClient, version: str, app: App, body: object
) -> tuple[int, Any]:
    response = await client.post(
        f"/api/{version}/events/{app.project_id}", json=body, headers=_dsn(app)
    )
    return response.status_code, response.json()


async def test_an_accepted_event_in_each_version(
    client: AsyncClient, sample_app: App
) -> None:
    answer = {
        "status": "success",
        "events_received": 1,
        "duplicates": 0,
        "message": "Successfully processed 1 analytics events",
    }
    assert await _post(client, "v1", sample_app, EVENT) == (200, answer)
    assert await _post(client, "v2", sample_app, EVENT) == (200, {"data": answer})


async def test_an_event_sent_to_both_versions_is_stored_once(
    client: AsyncClient, sample_app: App
) -> None:
    event = {**EVENT, "id": "one-id"}
    _, first = await _post(client, "v1", sample_app, event)
    _, again = await _post(client, "v2", sample_app, event)
    assert (first["duplicates"], again["data"]["duplicates"]) == (0, 1)


async def test_a_refused_event_in_each_version(
    client: AsyncClient, sample_app: App
) -> None:
    event = {"timestamp": EVENT["timestamp"]}
    status, v1 = await _post(client, "v1", sample_app, event)
    assert status == 422
    assert v1 == {
        "detail": [{"type": "missing", "loc": ["name"], "msg": "Field required"}]
    }
    status, v2 = await _post(client, "v2", sample_app, event)
    assert status == 422
    assert v2 == {
        "error": "UNPROCESSABLE_CONTENT",
        "message": "Invalid event data: name: missing",
        "errors": [],
        "request_id": None,
    }


async def test_a_v2_refusal_names_ten_fields_and_counts_the_rest(
    client: AsyncClient, sample_app: App
) -> None:
    _, body = await _post(client, "v2", sample_app, [{}] * 6)
    assert body["message"].endswith(", and 2 more")
    assert body["message"].count("missing") == 10


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("events/public", 401, "UNAUTHORIZED"),  # no credentials
        ("events/no-such-project", 404, "NOT_FOUND"),
        ("no/such/route", 404, "NOT_FOUND"),
    ],
)
async def test_an_http_error_in_each_version(
    client: AsyncClient, path: str, status: int, code: str
) -> None:
    v1 = await client.post(f"/api/v1/{path}", json=EVENT)
    v2 = await client.post(f"/api/v2/{path}", json=EVENT)
    assert (v1.status_code, v2.status_code) == (status, status)
    assert set(v1.json()) == {"detail"}
    assert v2.json() == {
        "error": code,
        "message": v1.json()["detail"],
        "errors": [],
        "request_id": None,
    }


async def test_missing_signature_headers_in_each_version(client: AsyncClient) -> None:
    v1 = await client.get("/api/v1/events/stats")
    v2 = await client.get("/api/v2/events/stats")
    assert (v1.status_code, v2.status_code) == (422, 422)
    assert ["header", "X-Key-ID"] in [e["loc"] for e in v1.json()["detail"]]
    assert v2.json()["error"] == "VALIDATION_ERROR"
    assert {"loc": "header.X-Key-ID", "type": "missing"} in v2.json()["errors"]


async def test_an_undecodable_body_in_each_version(client: AsyncClient) -> None:
    answers = {
        version: await client.post(
            f"/api/{version}/events/",
            content=b"not a deflate stream",
            headers={"Content-Encoding": "deflate"},
        )
        for version in ("v1", "v2")
    }
    assert {r.status_code for r in answers.values()} == {400}
    assert answers["v1"].json() == {"error": "Invalid compressed data"}
    assert answers["v2"].json()["message"] == "Invalid compressed data"
    assert answers["v2"].json()["error"] == "BAD_REQUEST"


async def test_a_reached_app_limit_in_each_version(
    client: AsyncClient, sample_app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(*_: object) -> None:
        raise rate_limiter.AppRateLimitExceeded(
            {"retry_after": 7, "reset": int(time.time()) + 7}, 5
        )

    monkeypatch.setattr(
        "app.services.core.event_core_service.enforce_ingest_limits", refuse
    )
    for version in ("v1", "v2"):
        response = await client.post(
            f"/api/{version}/events/{sample_app.project_id}",
            content=json.dumps(EVENT),
            headers=_dsn(sample_app),
        )
        assert response.status_code == 429
        assert response.headers["retry-after"] == "7"
        assert response.headers["x-ratelimit-limit"] == "5"
        body = response.json()
        if version == "v1":
            assert body == {"error": "App rate limit exceeded", "retry_after": 7}
        else:
            assert (body["error"], body["message"]) == (
                "TOO_MANY_REQUESTS",
                "App rate limit exceeded",
            )


async def test_a_reached_address_limit_in_each_version(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 1)
    for version, address in (("v1", "198.51.100.181"), ("v2", "198.51.100.182")):
        path, headers = f"/api/{version}/events/stats", {"X-Forwarded-For": address}
        await client.get(path, headers=headers)
        response = await client.get(path, headers=headers)
        assert response.status_code == 429
        body = response.json()
        if version == "v1":
            assert body == {
                "error": "Rate limit exceeded",
                "retry_after": int(response.headers["retry-after"]),
            }
        else:
            assert body["error"] == "TOO_MANY_REQUESTS"


async def test_the_stats_overview_in_each_version(
    dashboard_client: AsyncClient,
) -> None:
    v1 = (await dashboard_client.get("/api/v1/stats/overview")).json()
    v2 = (await dashboard_client.get("/api/v2/stats/overview")).json()
    assert set(v1) == {"total_events", "unique_users", "top_events", "hours"}
    assert v2 == {"data": v1}


async def test_a_signed_event_in_each_version(
    client: AsyncClient,
) -> None:
    """The HMAC route takes the same signed request in both versions."""
    key_id, secret = "test_app", "test-only-hmac-secret"
    body = json.dumps(EVENT).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), body + timestamp.encode(), hashlib.sha256
    ).hexdigest()
    headers = {
        "X-Key-ID": key_id,
        "X-Timestamp": timestamp,
        "X-HMAC-Signature": signature,
    }

    v1 = await client.post("/api/v1/events/", content=body, headers=headers)
    v2 = await client.post("/api/v2/events/", content=body, headers=headers)

    assert (v1.status_code, v2.status_code) == (200, 200)
    assert v1.json()["events_received"] == 1
    assert set(v2.json()) == {"data"}
    assert v2.json()["data"]["status"] == "success"


async def test_an_unexpected_error_in_each_version(
    sample_app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_: object) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(
        "app.services.core.event_core_service.enforce_ingest_limits", fail
    )
    transport = ASGITransport(app=create_application(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://localhost") as client:
        v1 = await _post(client, "v1", sample_app, EVENT)
        v2 = await _post(client, "v2", sample_app, EVENT)
    released = {
        "error": "INTERNAL_ERROR",
        "message": "An unexpected error occurred",
        "request_id": None,
    }
    assert v1 == (500, released)
    assert v2 == (500, {**released, "errors": []})


async def test_v2_overview_without_a_session_answers_as_documented(
    client: AsyncClient,
) -> None:
    """docs/event-format.md: v2 gives v1's status, and every refusal in the one error model."""
    v1 = await client.get("/api/v1/stats/overview")
    v2 = await client.get("/api/v2/stats/overview")
    assert v2.status_code == v1.status_code
    assert v2.headers["location"] == "/login?next=/api/v2/stats/overview"
    assert set(v2.json()) == {"error", "message", "errors", "request_id"}


async def test_v2_refusals_are_the_one_error_model(
    client: AsyncClient, sample_app: App
) -> None:
    r = await client.post("/api/v2/events/public", content=json.dumps({}))
    assert (r.status_code, r.json()["error"]) == (401, "UNAUTHORIZED")
    r = await client.get("/api/v2/events/public")
    assert (r.status_code, r.json()["error"], r.headers["allow"]) == (
        405,
        "METHOD_NOT_ALLOWED",
        "POST",
    )
    for accept in ({"Accept": "text/html"}, {"HX-Request": "true"}):
        r = await client.get("/api/v2/nope", headers=accept)
        assert (r.status_code, r.json()["error"]) == (404, "NOT_FOUND")
