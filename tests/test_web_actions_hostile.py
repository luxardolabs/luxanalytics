"""What the beacon records beside page views, sent through the public ingest by someone hostile or by an
unusual site: it stays what ADR-004 says, changes no figure and runs on no page."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from tests.test_dashboard_pages import PAGES

pytestmark = pytest.mark.db

CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
XSS = "\"'><img src=x onerror=alert(1)></script>"


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id="website_public_id_123456789",
        project_id="7000000000000001",
        app_id="www",
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


async def _post(
    client: AsyncClient, kind: str, visit: str = "b" * 32, **fields: Any
) -> int:
    r = await client.post(
        "/api/v2/web/7000000000000001/events",
        json={
            "visitor_id": "a" * 32,
            "visitor_kept": True,
            "session_id": visit,
            "beacon_version": 1,
            "events": [
                {
                    "id": uuid4().hex,
                    "type": kind,
                    "view_id": "c" * 32,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "path": "/",
                    **fields,
                }
            ],
        },
        headers={"Origin": "https://www.example.com", "User-Agent": CHROME},
    )
    return r.status_code


@pytest.mark.parametrize("host", ["my-app.example.net", "my_app.example.net"])
async def test_a_link_to_any_host_a_browser_opens_keeps_its_host(
    client: AsyncClient, db: AsyncSession, site: App, host: str
) -> None:
    assert await _post(client, "link", link_host=host) == 204
    [event] = (await db.execute(select(Event))).scalars()
    assert (event.properties or {}).get("link_host") == host


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("TypeError", "TypeError"),
        ("Jane Doe", None),
        ("jane@example.com", None),
        ("report.pdf", None),
        ("x" * 101, None),
        (7, None),
    ],
)
async def test_an_error_type_that_is_no_type_is_left_out(
    client: AsyncClient, db: AsyncSession, site: App, sent: object, kept: str | None
) -> None:
    assert await _post(client, "error", error_type=sent) == 204
    [event] = (await db.execute(select(Event))).scalars()
    assert (event.properties or {}).get("error_type") == kept


async def test_the_actions_change_no_figure_of_the_web_page(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(client, "view")
    await _post(client, "leave", visible_ms=1000, load_ms=50)

    async def figures() -> list[object]:
        return [
            await web_crud.view_counts(db, "www", 24),
            await web_crud.visit_counts(db, "www", 24),
            await web_crud.returning_visitors(db, "www", 24),
            await web_crud.pages(db, "www", 24),
            await web_crud.time_on_page(db, "www", 24),
            await web_crud.page_timings(db, "www", 24),
        ]

    before = await figures()
    for kind in ("link", "download", "form", "action", "rage_click", "error"):
        assert await _post(client, kind, label="x", path="/other") == 204
    assert await figures() == before


async def test_no_page_runs_markup_from_the_new_fields(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    client = dashboard_client
    for kind in ("link", "download", "form", "action", "rage_click", "error"):
        fields = dict.fromkeys(("label", "file", "element"), XSS)
        assert await _post(client, kind, **fields) == 204
    ids = (await db.execute(select(Event.id))).scalars().all()
    paths = [p.replace("test_app", "www") for p in PAGES if "_1" not in p]
    paths += [f"/dashboard/explorer/key/{k}" for k in ("label", "file", "element")]
    paths += [
        f"/dashboard/session/{'b' * 32}",
        *(f"/dashboard/events/detail/{i}" for i in ids),
    ]
    seen = 0
    for path in paths:
        response = await client.get(path)
        assert response.status_code == 200, path
        body = response.text
        assert "<img src=x" not in body, path
        seen += "img src=x" in body
    assert seen >= 3
