"""A site's own server sends its visitors' posts with the website's key (docs/adrs/006): whose address is
believed, by what, and the guide's example app, run as it is printed."""

import asyncio
import base64
import logging
import re
import runpy
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import maxminddb
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis_client import get_redis_client
from app.models.app_model import App
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event

pytestmark = pytest.mark.db

type Example = dict[str, Any]

ORIGIN = "https://www.example.com"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
VISITOR = "203.0.113.77"
GUIDE = Path(__file__).parents[1] / "docs" / "web-analytics.md"


def _website(app_id: str, project_id: str) -> App:
    return App(
        id=uuid4(),
        # Its own in each test: an accepted key is remembered for a minute.
        public_id=uuid4().hex,
        project_id=project_id,
        app_id=app_id,
        name=app_id,
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = _website("www", "7000000000000001")
    db.add(app)
    await db.flush()
    return app


@pytest_asyncio.fixture
async def other_site(db: AsyncSession) -> App:
    app = _website("shop", "7000000000000002")
    db.add(app)
    await db.flush()
    return app


def _batch() -> dict[str, Any]:
    return {
        "visitor_id": uuid4().hex,
        "session_id": uuid4().hex,
        "events": [
            {
                "id": uuid4().hex,
                "type": "view",
                "view_id": uuid4().hex,
                "timestamp": "2026-12-26T12:00:00.000Z",
                "path": "/about",
            }
        ],
    }


def _basic(key: str) -> str:
    return "Basic " + base64.b64encode(f"{key}:".encode()).decode()


async def _send(
    client: AsyncClient,
    site: App,
    *,
    authorization: str | None = None,
    addresses: tuple[str, ...] = (VISITOR,),
    origin: str = ORIGIN,
) -> Response:
    headers = [("User-Agent", CHROME), ("Origin", origin)]
    headers += [("X-Visitor-Address", address) for address in addresses]
    if authorization is not None:
        headers.append(("Authorization", authorization))
    return await client.post(
        f"/api/v2/web/{site.project_id}/events", json=_batch(), headers=headers
    )


async def _stored(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(Event)) or 0


class _Places:
    """A city file that names each address it is asked for as a city."""

    def get(self, address: str) -> object:
        return {"country": {"iso_code": "US"}, "city": {"names": {"en": address}}}


@pytest.fixture
def places(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GEOIP_DB_PATH", f"/geo/{uuid4()}.mmdb")
    monkeypatch.setattr(maxminddb, "open_database", lambda path, mode: _Places())


async def _cities(db: AsyncSession) -> list[object]:
    rows: list[Event | Device] = (await db.execute(select(Event.properties))).scalars()
    return [(properties or {}).get("city") for properties in rows]


async def test_beside_the_key_the_visitor_is_where_the_server_says(
    client: AsyncClient, db: AsyncSession, site: App, places: None
) -> None:
    answer = await _send(client, site, authorization=_basic(site.public_id))
    assert (answer.status_code, answer.content) == (204, b"")
    assert await _cities(db) == [VISITOR]


async def test_without_a_key_the_named_address_is_ignored(
    client: AsyncClient, db: AsyncSession, site: App, places: None
) -> None:
    assert (await _send(client, site)).status_code == 204
    assert await _cities(db) == ["127.0.0.1"]


@pytest.mark.parametrize(
    "header",
    [
        lambda site, other: _basic("no_such_key"),
        lambda site, other: _basic(other.public_id),
        lambda site, other: _basic(""),
        lambda site, other: _basic("\x00"),
        lambda site, other: _basic("cl\u00e9"),
        lambda site, other: "Basic %%%",
        lambda site, other: f"Bearer {site.public_id}",
        lambda site, other: "",
    ],
    ids=["wrong", "another-site", "empty", "nul", "accent", "base64", "bearer", "none"],
)
async def test_a_key_that_is_not_the_websites_is_refused(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    other_site: App,
    header: Callable[[App, App], str],
) -> None:
    answer = await _send(client, site, authorization=header(site, other_site))
    assert (answer.status_code, await _stored(db)) == (401, 0), answer.text


@pytest.mark.parametrize(
    "addresses",
    [(), ("",), ("unknown",), ("203.0.113.7, 10.0.0.1",), ("203.0.113.7", "10.0.0.1")],
    ids=["missing", "empty", "a-word", "a-list", "twice"],
)
async def test_the_key_without_one_valid_address_is_refused(
    client: AsyncClient, db: AsyncSession, site: App, addresses: tuple[str, ...]
) -> None:
    answer = await _send(
        client, site, authorization=_basic(site.public_id), addresses=addresses
    )
    assert (answer.status_code, await _stored(db)) == (400, 0), answer.text


async def test_the_key_does_not_open_another_host(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    answer = await _send(
        client,
        site,
        authorization=_basic(site.public_id),
        origin="https://evil.example",
    )
    assert (answer.status_code, await _stored(db)) == (403, 0)


async def test_the_named_address_is_kept_nowhere(
    span_exporter: InMemorySpanExporter,
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    caplog: pytest.LogCaptureFixture,
) -> None:
    key = _basic(site.public_id)
    with caplog.at_level(logging.DEBUG):
        for _ in range(2):  # the second is counted by the named address from the start
            assert (await _send(client, site, authorization=key)).status_code == 204
    rows: list[Event | Device] = [
        *(await db.execute(select(Event))).scalars(),
        *(await db.execute(select(Device))).scalars(),
    ]
    columns = [getattr(r, c.name) for r in rows for c in r.__table__.columns]
    assert VISITOR not in str(columns)
    records = [vars(r) for r in caplog.records if r.name.startswith("app")]
    assert records, "control: the app logged the requests"
    assert VISITOR not in str(records)
    assert site.public_id not in str(records)
    spans = [span.to_json() for span in span_exporter.get_finished_spans()]
    assert spans, "control: the requests were traced"
    assert VISITOR not in str(spans)
    redis_client = await get_redis_client()
    assert redis_client is not None
    keys = [str(name) async for name in redis_client.scan_iter()]
    assert keys, "control: the limits are counted in Redis"
    assert VISITOR not in str(keys)


# ── the request limit, which runs before the key is looked up ──


async def test_a_busy_sites_visitors_do_not_share_one_budget(
    client: AsyncClient, site: App
) -> None:
    key = _basic(site.public_id)
    codes = [
        (
            await _send(client, site, authorization=key, addresses=(f"198.51.100.{n}",))
        ).status_code
        for n in range(150)
    ]
    assert codes == [204] * 150


async def test_one_visitor_behind_a_server_is_still_limited(
    client: AsyncClient, site: App
) -> None:
    key = _basic(site.public_id)
    codes = {
        (await _send(client, site, authorization=key)).status_code for _ in range(150)
    }
    assert codes == {204, 429}
    other = await _send(client, site, authorization=key, addresses=("198.51.100.9",))
    assert other.status_code == 204


async def test_a_key_nobody_accepted_buys_no_budget(
    client: AsyncClient, site: App
) -> None:
    codes = [
        (
            await _send(
                client,
                site,
                authorization=_basic("no_such_key"),
                addresses=(f"198.51.100.{n}",),
            )
        ).status_code
        for n in range(150)
    ]
    assert (codes[0], codes[-1]) == (401, 429)


async def test_an_accepted_key_buys_no_budget_on_another_route(
    client: AsyncClient, site: App
) -> None:
    key = _basic(site.public_id)
    assert (await _send(client, site, authorization=key)).status_code == 204
    codes = [
        (
            await client.post(
                f"/api/v2/events/{site.project_id}",
                json={},
                headers={
                    "Authorization": key,
                    "X-Visitor-Address": f"198.51.100.{n}",
                },
            )
        ).status_code
        for n in range(150)
    ]
    assert codes[-1] == 429, codes


# ── the website's panel ──


async def test_the_panel_shows_the_dsn_the_site_posts_to(
    dashboard_client: AsyncClient, site: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EXTERNAL_URL", "https://analytics.example.com")
    page = await dashboard_client.get(f"/apps/{site.app_id}/detail")
    dsn = f"https://{site.public_id}@analytics.example.com/api/v2/web/{site.project_id}/events"
    assert page.status_code == 200
    assert dsn in page.text


# ── the guide's example ──


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[str], Example]:
    """Runs the guide's code as it is printed, with a DSN in the environment."""
    [code] = re.findall(r"```python\n(.*?)```", GUIDE.read_text(), re.DOTALL)
    path = tmp_path / "luxanalytics.py"
    path.write_text(code)

    def run(dsn: str) -> Example:
        monkeypatch.setenv("LUXANALYTICS_DSN", dsn)
        return runpy.run_path(str(path))

    return run


def _browser(example: Example) -> AsyncClient:
    shop = FastAPI()
    shop.include_router(example["router"])
    return AsyncClient(
        transport=ASGITransport(app=shop, client=(VISITOR, 40000)), base_url=ORIGIN
    )


def _dsn(site: App) -> str:
    return f"https://{site.public_id}@localhost/api/v2/web/{site.project_id}/events"


BROWSER = {
    "Origin": ORIGIN,
    "User-Agent": CHROME,
    "Content-Type": "text/plain;charset=UTF-8",
    "Cookie": "session=s3cret",
    "Authorization": "Basic s3cret",
    "Referer": f"{ORIGIN}/about?token=s3cret",
    "X-Visitor-Address": "192.0.2.1",
}


async def test_the_guides_app_counts_a_visit_where_the_visitor_is(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    places: None,
    start: Callable[[str], Example],
) -> None:
    example = start(_dsn(site))
    # The module's functions read `client` from its own globals.
    example["visits"].__globals__["client"] = client
    async with _browser(example) as browser:
        answer = await browser.post("/_lx/e", json=_batch(), headers=BROWSER)
        script = await browser.get("/_lx/b.js")
    assert (answer.status_code, answer.content) == (204, b"")
    assert await _cities(db) == [VISITOR]
    assert (script.status_code, "lx_visitor" in script.text) == (200, True)
    assert not {"set-cookie", "strict-transport-security"} & set(script.headers)


async def test_the_guides_app_passes_on_nothing_of_the_sites(
    site: App, start: Callable[[str], Example]
) -> None:
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request)
        return Response(503, headers={"Set-Cookie": "theirs=1"})

    example = start(_dsn(site))
    transport = httpx.MockTransport(analytics)
    async with AsyncClient(transport=transport) as fake:
        example["visits"].__globals__["client"] = fake
        async with _browser(example) as browser:
            headers = httpx.Headers({**BROWSER, "User-Agent": "Caf\u00e9"}, "latin-1")
            answer = await browser.post("/_lx/e", content=b"{}", headers=headers)
            large = await browser.post("/_lx/e", content=b"x" * 65537, headers=BROWSER)
    assert (answer.status_code, large.status_code) == (204, 413)
    assert "set-cookie" not in answer.headers
    [request] = sent
    assert "s3cret" not in str(request.headers.raw)
    assert "cookie" not in request.headers
    assert "referer" not in request.headers
    assert request.headers["x-visitor-address"] == VISITOR
    assert request.headers["authorization"] == _basic(site.public_id)
    assert site.public_id not in str(request.url)


@pytest.mark.parametrize("failure", ["down", "slow", "no-dsn"])
async def test_the_guides_app_does_not_notice_that_analytics_is_gone(
    site: App, start: Callable[[str], Example], failure: str
) -> None:
    async def analytics(request: httpx.Request) -> Response:
        if failure == "slow":
            await asyncio.sleep(30)
        raise httpx.ConnectError("refused")

    example = start("" if failure == "no-dsn" else _dsn(site))
    transport = httpx.MockTransport(analytics)
    async with AsyncClient(transport=transport) as fake:
        example["visits"].__globals__.update(client=fake, SECONDS=0.05)
        async with _browser(example) as browser:
            answer = await browser.post("/_lx/e", json=_batch(), headers=BROWSER)
            script = await browser.get("/_lx/b.js")
    assert answer.status_code == 204
    assert (script.status_code, script.content) == (200, b"")
