"""Tests for authentication paths: HMAC, DSN, project_id."""

import hashlib
import hmac
import json
import time
from base64 import b64encode
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_model import App
from app.models.event_model import Event


@pytest.mark.asyncio
async def test_hmac_auth_valid(client: AsyncClient) -> None:
    """Valid HMAC signature should be accepted."""
    from app.core.config import settings

    # Need at least one HMAC key configured
    hmac_keys = settings.hmac_keys_dict
    if not hmac_keys:
        pytest.skip("No HMAC keys configured")

    key_id = next(iter(hmac_keys))
    secret = hmac_keys[key_id]

    body = json.dumps(
        {
            "name": "test_event",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {},
        }
    ).encode()

    timestamp = str(int(time.time()))
    message = body + timestamp.encode()
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/events/",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-HMAC-Signature": signature,
            "X-Key-ID": key_id,
            "X-Timestamp": timestamp,
        },
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "success"
    assert data["events_received"] == 1


@pytest.mark.asyncio
async def test_hmac_auth_invalid_signature(client: AsyncClient) -> None:
    """Invalid HMAC signature should be rejected."""
    body = json.dumps(
        {
            "name": "test_event",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {},
        }
    ).encode()

    timestamp = str(int(time.time()))

    response = await client.post(
        "/api/v1/events/",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-HMAC-Signature": "invalid_signature",
            "X-Key-ID": "nonexistent_key",
            "X-Timestamp": timestamp,
        },
    )
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_hmac_auth_expired_timestamp(client: AsyncClient) -> None:
    """Expired timestamp should be rejected."""
    from app.core.config import settings

    hmac_keys = settings.hmac_keys_dict
    if not hmac_keys:
        pytest.skip("No HMAC keys configured")

    key_id = next(iter(hmac_keys))
    secret = hmac_keys[key_id]

    body = json.dumps(
        {
            "name": "test_event",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {},
        }
    ).encode()

    # 10 minutes ago — outside 5-minute window
    timestamp = str(int(time.time()) - 600)
    message = body + timestamp.encode()
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()

    response = await client.post(
        "/api/v1/events/",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-HMAC-Signature": signature,
            "X-Key-ID": key_id,
            "X-Timestamp": timestamp,
        },
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_dsn_auth_valid(client: AsyncClient, sample_app: App) -> None:
    """Valid DSN basic auth should be accepted."""
    body = json.dumps(
        {
            "name": "test_event",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {},
        }
    ).encode()

    auth_string = f"{sample_app.public_id}:"
    auth_header = "Basic " + b64encode(auth_string.encode()).decode()

    response = await client.post(
        f"/api/v1/events/{sample_app.project_id}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": auth_header,
        },
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_dsn_auth_invalid_project(client: AsyncClient) -> None:
    """Invalid project_id should return 404."""
    body = json.dumps(
        {
            "name": "test_event",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {},
        }
    ).encode()

    response = await client.post(
        "/api/v1/events/nonexistent_project",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_dashboard_requires_auth(client: AsyncClient) -> None:
    """Dashboard pages should require authentication."""
    response = await client.get("/dashboard/overview", follow_redirects=False)
    # require_auth answers an anonymous GET with 303 See Other to the login page, carrying the
    # requested path as `next` — assert exactly that, not "some non-200".
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/dashboard/overview"


@pytest.mark.db
async def test_set_app_context_requires_a_dashboard_session(
    client: AsyncClient,
) -> None:
    # An anonymous POST must not set the dashboard's app-context cookie.
    response = await client.post(
        "/set-app-context", data={"app_id": "test_app"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    assert "analytics_app_id" not in response.headers.get("set-cookie", "")


@pytest.mark.db
async def test_stats_overview_requires_a_dashboard_session(client: AsyncClient) -> None:
    # Cross-app analytics; it used to answer anonymous callers (LUXANALYTI-62).
    response = await client.get("/api/v1/stats/overview", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.db
async def test_stats_overview_answers_a_logged_in_session(
    client: AsyncClient, sample_events: list[dict[str, object]]
) -> None:
    client.base_url = "https://test"  # the session cookie is https_only
    login = await client.post(
        "/login",
        data={
            "username": settings.DASHBOARD_USERNAME,
            "password": settings.DASHBOARD_PASSWORD,
        },
        headers={"X-Forwarded-For": "198.51.100.62"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    response = await client.get("/api/v1/stats/overview")
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["hours"] == 24
    assert body["total_events"] >= 1
    assert all(set(e) == {"name", "count"} for e in body["top_events"])


@pytest.mark.db
async def test_switching_app_redirects_to_the_same_page_without_its_app_id(
    client: AsyncClient,
) -> None:
    client.base_url = "https://test"
    await client.post(
        "/login",
        data={
            "username": settings.DASHBOARD_USERNAME,
            "password": settings.DASHBOARD_PASSWORD,
        },
        headers={"X-Forwarded-For": "198.51.100.95"},
        follow_redirects=False,
    )
    response = await client.post(
        "/set-app-context",
        data={"app_id": "other_app"},
        headers={
            "HX-Current-URL": "https://test/dashboard/events?hours=24&app_id=test_app&page=2"
        },
    )
    assert response.status_code == 204
    # Same page and filters, but no app_id to override the cookie that now names other_app, and
    # no page number: the other app's list starts at its first page.
    assert response.headers["hx-redirect"] == "/dashboard/events?hours=24"
    assert "analytics_app_id=other_app" in response.headers["set-cookie"]


def _signed_hmac_post(key_id: str) -> tuple[bytes, dict[str, str]]:
    """A correctly signed single-event body for `key_id` (from the suite's HMAC_KEYS)."""
    body = json.dumps(
        {"name": "app_opened", "timestamp": "2026-10-06T12:00:00Z", "metadata": {}}
    ).encode()
    timestamp = str(int(time.time()))
    secret = settings.hmac_keys_dict[key_id]
    signature = hmac.new(
        secret.encode(), body + timestamp.encode(), hashlib.sha256
    ).hexdigest()
    return body, {
        "Content-Type": "application/json",
        "X-HMAC-Signature": signature,
        "X-Key-ID": key_id,
        "X-Timestamp": timestamp,
    }


@pytest.mark.db
async def test_hmac_ingest_is_refused_for_an_app_marked_inactive(
    client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    """Inactive stops an app's HMAC ingest, as it stops its DSN ingest (owner ruling, 2026-10-27).
    sample_app is the suite's HMAC key `test_app`."""
    sample_app.is_active = False
    await db.flush()
    body, headers = _signed_hmac_post(sample_app.app_id)

    response = await client.post("/api/v1/events/", content=body, headers=headers)

    assert response.status_code == 403, response.text
    stored = await db.execute(
        select(func.count()).select_from(Event).where(Event.app_id == sample_app.app_id)
    )
    assert stored.scalar_one() == 0


@pytest.mark.db
async def test_hmac_ingest_for_an_active_app_is_accepted(
    client: AsyncClient, sample_app: App
) -> None:
    body, headers = _signed_hmac_post(sample_app.app_id)

    response = await client.post("/api/v1/events/", content=body, headers=headers)

    assert response.status_code == 200, response.text
