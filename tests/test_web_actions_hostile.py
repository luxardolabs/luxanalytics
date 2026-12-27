"""What the beacon records beside page views, sent through the public ingest by someone hostile or by an
unusual site: it stays what ADR-004 says, changes no figure and runs on no page."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.event_crud import event_crud
from app.crud.retention_crud import retention_crud
from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.daily_total_model import DailyTotal
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.services.core.erasure_core_service import ErasureCoreService
from tests.test_dashboard_pages import PAGES
from tests.website_rows import last_hours

pytestmark = pytest.mark.db

CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
KINDS = ("link", "download", "form", "action", "rage_click", "error")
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
        ("QuotaExceededError", "QuotaExceededError"),
        ("JaneDoe", "Error"),
        ("jane@example.com", "Error"),
        (7, "Error"),
        (None, "Error"),
    ],
)
async def test_an_error_is_stored_as_a_type_browsers_define(
    client: AsyncClient, db: AsyncSession, site: App, sent: object, kept: str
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
        visits, bounces, _acted, per_visit = await web_crud.visit_counts(
            db, last_hours("www", 24)
        )
        return [
            (visits, bounces, per_visit),
            await web_crud.view_counts(db, last_hours("www", 24)),
            await web_crud.returning_visitors(db, last_hours("www", 24)),
            await web_crud.pages(db, last_hours("www", 24)),
            await web_crud.time_on_page(db, last_hours("www", 24)),
            await web_crud.page_timings(db, last_hours("www", 24)),
        ]

    before = await figures()
    for kind in KINDS:
        assert await _post(client, kind, label="x", path="/other") == 204
    assert await figures() == before


async def test_no_page_runs_markup_from_the_new_fields(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    client = dashboard_client
    for kind in KINDS:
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


async def _late(client: AsyncClient, db: AsyncSession, kind: str) -> datetime:
    """A visit of yesterday, and `kind` from its tab, left open, today."""
    now = datetime.now(UTC)
    before = now - timedelta(days=1)
    assert await _post(client, "view", timestamp=before.isoformat()) == 204
    await db.execute(update(Event).values(received_at=before))
    assert await _post(client, kind, label="x") == 204
    return now


@pytest.mark.parametrize(("kind", "people"), [("action", 1), ("error", 0)])
async def test_an_error_alone_makes_no_visit_in_a_days_totals(
    client: AsyncClient, db: AsyncSession, site: App, kind: str, people: int
) -> None:
    now = await _late(client, db, kind)
    await retention_crud.store_totals(db, "www", now.date())
    [total] = (await db.execute(select(DailyTotal))).scalars()
    assert (total.visitors, total.visits) == (people, people)


async def test_a_late_error_does_not_lengthen_the_visit(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _late(client, db, "error")
    _, first, last = await event_crud.get_session_span(db, "b" * 32, "www")
    assert first is not None
    assert last is not None
    assert last - first < timedelta(minutes=30)


async def test_totals_and_erasure_hold_every_new_event(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for kind in ("view", "leave", *KINDS):
        assert await _post(client, kind, label="x") == 204
    await retention_crud.store_totals(db, "www", datetime.now(UTC).date())
    [total] = (await db.execute(select(DailyTotal))).scalars()
    assert (total.events, total.visitors, total.visits) == (8, 1, 1)
    erased = await ErasureCoreService(db).erase("a" * 32, "www")
    assert (erased.events, erased.devices) == (8, 1)
    for model in (Event, Device):
        left = await db.execute(select(func.count()).select_from(model))
        assert left.scalar_one() == 0
