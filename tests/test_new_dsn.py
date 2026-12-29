"""A website's DSN is replaced from its panel (docs/adrs/006): the new one works and the one before it
is refused from then on. Nothing else about the website changes, and no other app has the action."""

import base64
import json
import logging
import re
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_model import App
from app.models.enum_model import AppKind

pytestmark = pytest.mark.db

PATH = "/apps/www/dsn"


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id=uuid4().hex,
        project_id="7000000000000009",
        app_id="www",
        name="Site",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


async def _post(client: AsyncClient, site: App, key: str) -> int:
    """The status of one visit the site's server sends with that key."""
    view = {
        "id": uuid4().hex,
        "type": "view",
        "view_id": uuid4().hex,
        "timestamp": "2026-12-26T12:00:00.000Z",
        "path": "/about",
    }
    response = await client.post(
        f"/api/v2/web/{site.project_id}/events",
        json={
            "visitor_id": uuid4().hex,
            "session_id": uuid4().hex,
            "events": [view],
        },
        headers={
            "Origin": "https://www.example.com",
            "Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode(),
            "X-Visitor-Address": "203.0.113.77",
        },
    )
    return response.status_code


async def test_the_new_dsn_works_and_the_one_before_is_refused(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    before = site.public_id
    kept = (site.project_id, site.name, site.allowed_hosts, site.is_active)
    assert await _post(dashboard_client, site, before) == 204

    response = await dashboard_client.post(PATH)
    assert response.status_code == 200
    await db.refresh(site)
    assert site.public_id != before
    assert re.fullmatch("[a-z0-9]{32}", site.public_id)
    assert (site.project_id, site.name, site.allowed_hosts, site.is_active) == kept

    assert f"{site.public_id}@test/api/v2/web/{site.project_id}/events" in response.text
    assert before not in response.text
    toast = json.loads(response.headers["hx-trigger"])["showtoast"]
    assert toast["type"] == "success"
    assert "closepanel" not in response.headers["hx-trigger"]

    assert await _post(dashboard_client, site, before) == 401
    assert await _post(dashboard_client, site, site.public_id) == 204


async def test_only_a_websites_panel_offers_it(
    dashboard_client: AsyncClient, site: App, sample_app: App
) -> None:
    website = (await dashboard_client.get("/apps/www/detail")).text
    assert f'hx-post="{PATH}"' in website
    mobile = (await dashboard_client.get(f"/apps/{sample_app.app_id}/detail")).text
    assert "/dsn" not in mobile


async def test_an_app_in_peoples_phones_keeps_its_dsn(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    before = sample_app.public_id
    response = await dashboard_client.post(f"/apps/{sample_app.app_id}/dsn")
    assert response.status_code == 404
    await db.refresh(sample_app)
    assert sample_app.public_id == before


async def test_it_needs_a_sign_in(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    before = site.public_id
    response = await client.post(PATH, follow_redirects=False)
    assert response.status_code in (303, 401)
    await db.refresh(site)
    assert site.public_id == before


async def test_neither_key_is_logged_or_traced(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    caplog: pytest.LogCaptureFixture,
    span_exporter: InMemorySpanExporter,
) -> None:
    before = site.public_id
    with caplog.at_level(logging.DEBUG):
        assert (await dashboard_client.post(PATH)).status_code == 200
    await db.refresh(site)
    told = str([vars(r) for r in caplog.records if r.name.startswith("app")])
    traced = str([span.to_json() for span in span_exporter.get_finished_spans()])
    assert "Website DSN replaced" in told
    assert "replace_website_key" in traced
    for key in (before, site.public_id):
        assert key not in told
        assert key not in traced
