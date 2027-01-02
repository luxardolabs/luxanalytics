"""A site's own server sends its visitors' posts with the website's key (docs/adrs/006): whose address is
believed, by what, and the module a website copies (scripts/website/luxanalytics.py), run as it ships."""

import asyncio
import base64
import gc
import importlib.util
import ipaddress
import itertools
import json
import logging
import os
import random
import re
import runpy
import ssl
import sys
import time
import warnings
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import httpx
import maxminddb
import pytest
import pytest_asyncio
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from httpx import ASGITransport, AsyncClient, Response
from jinja2 import Environment, FileSystemLoader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.staticfiles import StaticFiles

from app.core.config import settings
from app.core.redis_client import close_redis_client, get_redis_client
from app.core.site_auth import know_websites
from app.core.site_sender import budget_address
from app.main import create_application, lifespan
from app.models.app_model import App
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit

pytestmark = pytest.mark.db

# The module is loaded from its file, as a site has it, so it has no type here.
type Example = Any

ORIGIN = "https://www.example.com"
FAKE_DSN = "https://k3y-of-the-website@analytics.example.com/api/v2/web/1/events"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
VISITOR = "203.0.113.77"
ATTACKER = "203.0.113.66"
# How long the example is kept at the edge of its timeout.
SLOW_SECONDS = 8
REPO = Path(__file__).parents[1]
GUIDE = REPO / "docs" / "web-analytics.md"
MODULE = REPO / "scripts" / "website" / "luxanalytics.py"
HEAD = MODULE.with_name("luxanalytics_head.html")


def _website(app_id: str, project_id: str) -> App:
    return App(
        id=uuid4(),
        # Its own in each test: a right key is remembered.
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
    events = (await db.execute(select(Event))).scalars()
    return [(event.properties or {}).get("city") for event in events]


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
    assert site.public_id not in str(spans)
    redis_client = await get_redis_client()
    assert redis_client is not None
    keys = [str(name) async for name in redis_client.scan_iter()]
    assert keys, "control: the limits are counted in Redis"
    assert VISITOR not in str(keys)
    assert site.public_id not in str(keys)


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


# ── the module a website copies ──


@pytest.fixture
def module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The file as it ships, under the name a site gives it."""
    spec = importlib.util.spec_from_file_location("luxanalytics", MODULE)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "luxanalytics", loaded)
    spec.loader.exec_module(loaded)
    return loaded


def _peer(request: Request) -> str | None:
    return request.client.host if request.client else None


def _crowd() -> Callable[[Request], str]:
    """Every post from a visitor of its own, so the limit for each visitor stays out of it."""
    visitors = itertools.count()
    return lambda _: str(ipaddress.ip_address("198.18.0.0") + next(visitors))


@pytest.fixture
def start(module: ModuleType) -> Callable[..., Example]:
    """The module with a site's three functions, as a page anyone agreed on has them."""

    def run(dsn: str, **given: Any) -> Example:
        site: dict[str, Any] = {
            "visitor_address": _peer,
            "may_count": lambda _: True,
            "has_consent": lambda _: True,
        }
        return module.LuxAnalytics(dsn, **(site | given))

    return run


def _shop(example: Example) -> FastAPI:
    shop = FastAPI()
    shop.include_router(example.router)
    return shop


def _browser(example: Example) -> AsyncClient:
    transport = ASGITransport(app=_shop(example), client=(VISITOR, 40000))
    return AsyncClient(transport=transport, base_url=ORIGIN)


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


async def test_the_module_counts_a_visit_where_the_visitor_is(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    places: None,
    start: Callable[..., Example],
) -> None:
    example = start(_dsn(site))
    example._transport = client._transport
    async with _browser(example) as browser:
        answer = await browser.post("/_lx/e", json=_batch(), headers=BROWSER)
        script = await browser.get("/_lx/b.js")
    assert (answer.status_code, answer.content) == (204, b"")
    assert await _cities(db) == [VISITOR]
    assert (script.status_code, "lx_visitor" in script.text) == (200, True)
    assert not {"set-cookie", "strict-transport-security"} & set(script.headers)


async def test_the_module_passes_on_nothing_of_the_sites(
    site: App, start: Callable[..., Example]
) -> None:
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request)
        return Response(503, headers={"Set-Cookie": "theirs=1"})

    example = start(_dsn(site))
    transport = httpx.MockTransport(analytics)
    async with AsyncClient(transport=transport) as fake:
        example._transport = fake._transport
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
async def test_the_module_does_not_notice_that_analytics_is_gone(
    site: App, start: Callable[..., Example], failure: str
) -> None:
    def analytics(request: httpx.Request) -> Response:
        if failure == "slow":
            raise httpx.ReadTimeout("no answer")
        raise httpx.ConnectError("refused")

    example = start("" if failure == "no-dsn" else _dsn(site))
    transport = httpx.MockTransport(analytics)
    async with AsyncClient(transport=transport) as fake:
        example._transport = fake._transport
        async with _browser(example) as browser:
            answer = await browser.post("/_lx/e", json=_batch(), headers=BROWSER)
            script = await browser.get("/_lx/b.js")
    assert answer.status_code == 204
    assert (script.status_code, script.content) == (200, b"")


# ── what one visitor can do to the others ──


async def _visit(
    example: Example, address: str, origin: str = ORIGIN, agent: str = CHROME
) -> int:
    transport = ASGITransport(app=_shop(example), client=(address, 40000))
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        answer = await browser.post(
            "/_lx/e", json=_batch(), headers={"Origin": origin, "User-Agent": agent}
        )
    return answer.status_code


@pytest.mark.parametrize("attack", [0, 100], ids=["control", "one-attacker"])
async def test_one_visitor_does_not_silence_a_quiet_site(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    start: Callable[..., Example],
    attack: int,
) -> None:
    example = start(_dsn(site))
    example._transport = client._transport
    for _ in range(attack):  # under the 120 a minute the module allows
        await _visit(example, ATTACKER, origin="https://evil.example")
    for n in range(10):
        assert await _visit(example, f"198.51.100.{n}") == 204
    assert await _stored(db) == 10


@pytest.mark.parametrize(
    ("path", "refusal"),
    [
        ("/api/v2/web/{project}/events", 403),
        ("/api/v2/events/{project}", 401),
        ("/api/v1/events/{project}", 401),
        ("/api/v2/events/public", 401),
        ("/api/v1/events/public", 401),
    ],
)
async def test_the_key_opens_no_way_around_the_websites_endpoint(
    client: AsyncClient, db: AsyncSession, site: App, path: str, refusal: int
) -> None:
    """The SDK's routes check no Origin and store the user id they are sent."""
    event = {
        "name": "screen_viewed",
        "timestamp": "2026-12-26T12:00:00Z",
        "user_id": "jane@example.com",
        "metadata": {"device_id": uuid4().hex, "platform": "web"},
    }
    answer = await client.post(
        path.format(project=site.project_id),
        json=event,
        headers={
            "Authorization": _basic(site.public_id),
            "X-Visitor-Address": ATTACKER,
            "Origin": "https://evil.example",
            "User-Agent": CHROME,
        },
    )
    assert (answer.status_code, await _stored(db)) == (refusal, 0), answer.text


@pytest.mark.parametrize("with_key", [False, True], ids=["control", "key-of-another"])
async def test_a_websites_key_buys_no_requests_at_another_website(
    client: AsyncClient, site: App, other_site: App, with_key: bool
) -> None:
    key = _basic(site.public_id)
    first = await client.post(
        f"/api/v2/web/{site.project_id}/events",
        json=_batch(),
        headers={
            "Authorization": key,
            "X-Visitor-Address": "198.51.100.250",
            "Origin": ORIGIN,
            "User-Agent": CHROME,
        },
    )
    assert first.status_code == 204
    codes = []
    for n in range(150):
        headers = {
            "X-Visitor-Address": f"192.0.2.{n}",
            "Origin": "https://evil.example",
        }
        if with_key:
            headers["Authorization"] = key
        answer = await client.post(
            f"/api/v2/web/{other_site.project_id}/events", json={}, headers=headers
        )
        codes.append(answer.status_code)
    assert codes[-1] == 429, codes


@pytest.mark.parametrize("cause", ["control-wrong-key", "no-address"])
async def test_a_site_that_counts_nothing_can_read_why_in_the_log(
    client: AsyncClient, site: App, caplog: pytest.LogCaptureFixture, cause: str
) -> None:
    """ "No visit at all is a host missing from the website's list, or a refused DSN"."""
    key = "nope" if cause == "control-wrong-key" else site.public_id
    with caplog.at_level(logging.INFO):
        answer = await client.post(
            f"/api/v2/web/{site.project_id}/events",
            json=_batch(),
            headers={
                "Authorization": _basic(key),
                "X-Visitor-Address": "",
                "Origin": ORIGIN,
                "User-Agent": CHROME,
            },
        )
    assert answer.status_code in (400, 401)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "refused, and nothing in the log says so"


async def _raw(
    example: Example,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
    *,
    done: bool,
) -> int:
    messages: list[dict[str, Any]] = [
        {
            "type": "http.request",
            "body": chunk,
            "more_body": not (done and n == len(chunks) - 1),
        }
        for n, chunk in enumerate(chunks)
    ]
    sent: list[Any] = []

    async def receive() -> Any:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/_lx/e",
        "raw_path": b"/_lx/e",
        "query_string": b"",
        "root_path": "",
        "scheme": "https",
        "headers": headers,
        "client": (ATTACKER, 1),
        "server": ("www.example.com", 443),
    }
    await _shop(example)(scope, receive, send)
    return int(sent[0]["status"]) if sent else 0


async def test_an_odd_user_agent_never_fails_the_sites_pages(
    start: Callable[..., Example],
) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        writer.write(b"\x00garbage\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    example = start(f"http://key@127.0.0.1:{port}/api/v2/web/1/events")
    for agent in ("a\x01b", "a\x7f", "Caf\u00e9", ""):
        scope_headers = [
            (b"origin", ORIGIN.encode()),
            (b"user-agent", agent.encode("latin-1")),
        ]
        assert await _raw(example, scope_headers, [b"{}"], done=True) == 204
    server.close()


@pytest.mark.parametrize("done", [True, False], ids=["control", "cut-off"])
async def test_a_visitor_who_hangs_up_is_no_error_of_the_sites(
    start: Callable[..., Example], done: bool
) -> None:
    example = start(FAKE_DSN, transport=httpx.MockTransport(lambda _: Response(204)))
    await _raw(example, [(b"origin", ORIGIN.encode())], [b"{"], done=done)


async def test_a_script_in_hand_is_served_while_analytics_is_dead(
    start: Callable[..., Example],
) -> None:
    """The copy is an hour old: one request asks for a new one, and no page waits for it."""
    asked, gives_up = 0, asyncio.Event()

    async def analytics(request: httpx.Request) -> Response:
        nonlocal asked
        asked += 1
        await gives_up.wait()
        raise httpx.ReadTimeout("no answer")

    example = start(FAKE_DSN, transport=httpx.MockTransport(analytics))
    example._script = b"the last one"
    async with _browser(example) as browser:
        answers = [await browser.get("/_lx/b.js") for _ in range(20)]
        while not asked:
            await asyncio.sleep(0)
        assert (asked, example._asking.done()) == (1, False)
        gives_up.set()
        await asyncio.wait({example._asking})
        answers.append(await browser.get("/_lx/b.js"))
    assert {answer.content for answer in answers} == {b"the last one"}
    assert asked == 1, "the next one asks in a minute"
    await example.close()


async def test_a_website_that_is_off_says_so_in_the_log(
    client: AsyncClient, db: AsyncSession, site: App, caplog: pytest.LogCaptureFixture
) -> None:
    site.is_active = False
    await db.flush()
    with caplog.at_level(logging.WARNING):
        answer = await _send(client, site, authorization=_basic(site.public_id))
    assert answer.status_code == 404
    assert "no active website" in caplog.text


async def test_the_start_knows_the_websites_that_are_on(
    owner_session: AsyncSession,
) -> None:
    apps = [_website(f"w{n}", f"800000000000000{n}") for n in range(4)]
    apps[1].is_active = False
    apps[2].soft_delete()
    apps[3].kind, apps[3].allowed_hosts = AppKind.MOBILE, []
    owner_session.add_all(apps)
    await owner_session.commit()
    keys = [(app.project_id, app.public_id) for app in apps]
    async with lifespan(create_application()):
        pass

    def counted_by(project_id: str, key: str) -> str:
        headers = {"authorization": _basic(key), "x-visitor-address": VISITOR}
        raw = [(name.encode(), value.encode()) for name, value in headers.items()]
        scope = {"type": "http", "headers": raw, "client": ("127.0.0.1", 1)}
        return budget_address(Request(scope), project_id)

    assert [counted_by(*key) for key in keys] == [VISITOR, *["127.0.0.1"] * 3]


@pytest.mark.parametrize("why", ["deactivated", "wrong-key"])
async def test_a_refused_website_does_not_silence_another_on_the_same_server(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    other_site: App,
    start: Callable[..., Example],
    why: str,
) -> None:
    """The refused one's posts are counted by the server's address, and use its budget up."""
    await know_websites()
    key = "old" if why == "wrong-key" else other_site.public_id
    if why == "deactivated":
        other_site.is_active = False
        await db.flush()
    old = start(f"https://{key}@localhost/api/v2/web/{other_site.project_id}/events")
    old._transport = client._transport
    for _ in range(110):
        await _visit(old, ATTACKER)
    refused = await _send(client, other_site, authorization=_basic(key))
    assert refused.status_code == 429, "control: the server's budget is spent"
    good = start(_dsn(site))
    good._transport = client._transport
    for n in range(10):
        await _visit(good, f"198.51.100.{n}")
    assert await _stored(db) == 10


# ── the example's connections, over real sockets ──


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncHTTPTransport]:
    """Every real transport the example makes."""
    made: list[httpx.AsyncHTTPTransport] = []
    begin = httpx.AsyncHTTPTransport.__init__

    def noted(self: httpx.AsyncHTTPTransport, *args: Any, **given: Any) -> None:
        begin(self, *args, **given)
        made.append(self)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", noted)
    return made


async def _burst(example: Example, visits: int) -> None:
    async with _browser(example) as browser:
        answers = await asyncio.gather(
            *(browser.post("/_lx/e", content=b"{}") for _ in range(visits))
        )
    assert {answer.status_code for answer in answers} == {204}


async def test_no_post_queues_for_a_connection(
    site: App, start: Callable[..., Example]
) -> None:
    """A flood while nothing is answered: a few wait, the others are let go at once."""
    gives_up = asyncio.Event()
    waiting = 0

    async def analytics(request: httpx.Request) -> Response:
        nonlocal waiting
        waiting += 1
        await gives_up.wait()
        raise httpx.ReadTimeout("no answer")

    example = start(_dsn(site), visitor_address=_crowd())
    async with AsyncClient(transport=httpx.MockTransport(analytics)) as fake:
        example._transport = fake._transport
        async with _browser(example) as browser:
            posts = [
                asyncio.create_task(browser.post("/_lx/e", content=b"{}"))
                for _ in range(200)
            ]
            _, left = await asyncio.wait(posts, timeout=2)
            assert (len(left), waiting) == (50, 50)
            gives_up.set()
            answers = await asyncio.gather(*posts)
            await browser.post("/_lx/e", content=b"{}")
    assert {answer.status_code for answer in answers} == {204}
    assert waiting == 51, "the places are free again"


async def test_a_hung_analytics_does_not_hold_the_sites_own_stop(
    start: Callable[..., Example],
) -> None:
    """`docker stop` kills after 10 seconds, and the site's stop waits for its requests."""

    async def never(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.read(65536):
            pass
        writer.close()

    hung = await asyncio.start_server(never, "127.0.0.1", 0)
    port = hung.sockets[0].getsockname()[1]
    example = start(f"http://key@127.0.0.1:{port}/api/v2/web/1/events")
    began = time.monotonic()
    assert await _visit(example, VISITOR) == 204
    assert time.monotonic() - began < 9
    hung.close()


@pytest.mark.parametrize("kind", ["text/html; charset=utf-8", None])
async def test_a_page_that_is_not_the_script_is_not_served_as_it(
    start: Callable[..., Example], kind: str | None
) -> None:
    def analytics(request: httpx.Request) -> Response:
        return Response(
            200, content=b"Back soon", headers={"Content-Type": kind} if kind else {}
        )

    example = start("https://key@analytics.example.com/api/v2/web/1/events")
    async with AsyncClient(transport=httpx.MockTransport(analytics)) as fake:
        example._transport = fake._transport
        async with _browser(example) as browser:
            script = await browser.get("/_lx/b.js")
    assert (script.content, script.headers["cache-control"]) == (b"", "no-store")


async def test_an_analytics_as_slow_as_the_timeout_costs_no_connection(
    start: Callable[..., Example],
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    opened: list[httpx.AsyncHTTPTransport],
) -> None:
    """Answers that come just as the example gives up, on a faster clock."""
    timeout = 0.2

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                assert b"content-length: 2" in head.lower()
                await reader.readexactly(2)
                await asyncio.sleep(random.uniform(timeout - 0.03, timeout + 0.001))
                writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=1000)
    port = server.sockets[0].getsockname()[1]
    example = start(
        f"http://key@127.0.0.1:{port}/api/v2/web/1/events", visitor_address=_crowd()
    )
    monkeypatch.setattr(module, "STEP_SECONDS", httpx.Timeout(timeout))
    ends = time.monotonic() + SLOW_SECONDS
    while time.monotonic() < ends:
        await _burst(example, 40)
    assert len(opened) >= 40, "control: real connections were made"
    assert [c for made in opened for c in made._pool.connections] == []
    server.close()


async def test_connecting_as_slow_as_the_timeout_leaves_no_socket_open(
    start: Callable[..., Example], module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A site too busy to notice in time that it is connected, on a faster clock."""
    timeout = 0.1

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                await reader.readexactly(2)
                writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, backlog=1000)
    port = server.sockets[0].getsockname()[1]
    example = start(
        f"http://key@127.0.0.1:{port}/api/v2/web/1/events", visitor_address=_crowd()
    )
    monkeypatch.setattr(module, "STEP_SECONDS", httpx.Timeout(timeout))
    loop = asyncio.get_running_loop()
    gc.collect()
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always", ResourceWarning)
        for n in range(30):
            for wait in (0.001 * n, 0.001 * n + 0.01):
                loop.call_later(wait, time.sleep, timeout)
            await _burst(example, 40)
        await asyncio.sleep(0.05)
        gc.collect()
    assert [str(w.message) for w in told if w.category is ResourceWarning] == []
    server.close()


async def test_an_analytics_that_never_finishes_tls_leaves_no_socket_open(
    start: Callable[..., Example], module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = 0  # by this server, which lets go when the example does

    async def never(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal held
        held += 1
        try:
            while await reader.read(65536):
                pass
        except ConnectionError:
            pass
        finally:
            held -= 1
            writer.close()

    server = await asyncio.start_server(never, "127.0.0.1", 0, backlog=1000)
    port = server.sockets[0].getsockname()[1]
    example = start(f"https://key@127.0.0.1:{port}/api/v2/web/1/events")
    monkeypatch.setattr(module, "STEP_SECONDS", httpx.Timeout(0.2))
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        await _burst(example, 20)
    await asyncio.sleep(0.5)
    left = len(os.listdir("/proc/self/fd")) - before - held
    server.close()
    assert left <= 5


# ── what LuxAnalytics answers never reaches a visitor, or holds a page ──


class _Drip(httpx.AsyncByteStream):
    """An answer that comes a byte at a time, each well inside httpx's limit for one read."""

    def __init__(self) -> None:
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while self.sent < 1000:
            await asyncio.sleep(0.01)
            self.sent += 1
            yield b"x"


JAVASCRIPT = {"Content-Type": "text/javascript"}


async def test_a_cookie_of_one_answer_never_goes_out_with_the_next_visitor(
    start: Callable[..., Example],
) -> None:
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request)
        return Response(204, headers={"Set-Cookie": "theirs=1"})

    example = start(FAKE_DSN, transport=httpx.MockTransport(analytics))
    for address in ("198.51.100.1", "198.51.100.2"):
        assert await _visit(example, address) == 204
    assert ["cookie" in request.headers for request in sent] == [False, False]


def _corrupt(_: httpx.Request) -> Response:
    raise ssl.SSLError("record layer failure")


@pytest.mark.parametrize(
    "answer",
    [
        _corrupt,
        lambda _: Response(302, headers={"Location": "https:x"}),
        lambda _: Response(302, headers={"Location": "http://xn--zz/"}),
        lambda _: Response(302, headers={"Location": "https://elsewhere.test/"}),
        lambda _: Response(401, text="wrong key"),
    ],
    ids=["corrupt-tls", "no-host", "bad-host", "elsewhere", "refused"],
)
async def test_no_broken_answer_is_an_error_for_the_visitor(
    start: Callable[..., Example],
    answer: Callable[[httpx.Request], Response],
    caplog: pytest.LogCaptureFixture,
) -> None:
    hosts: set[str] = set()

    def analytics(request: httpx.Request) -> Response:
        hosts.add(request.url.host)
        return answer(request)

    example = start(FAKE_DSN, transport=httpx.MockTransport(analytics))
    with caplog.at_level(logging.DEBUG):
        async with _browser(example) as browser:
            script = await browser.get("/_lx/b.js")
            post = await browser.post("/_lx/e", content=b"typed", headers=BROWSER)
    assert (script.status_code, script.content, post.status_code) == (200, b"", 204)
    assert hosts == {"analytics.example.com"}
    ours = [vars(r) for r in caplog.records if r.name == "luxanalytics"]
    assert len(ours) == 2, "each failure is logged once"
    for secret in ("k3y-of-the-website", "typed", VISITOR):
        assert secret not in str(ours)


@pytest.mark.parametrize("what", ["slow", "large"])
async def test_a_script_too_slow_or_too_large_is_given_up(
    start: Callable[..., Example],
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    monkeypatch.setattr(module, "MAX_ANSWER_SECONDS", 0.3)
    drip = _Drip()

    def analytics(request: httpx.Request) -> Response:
        if what == "slow":
            return Response(200, stream=drip, headers=JAVASCRIPT)
        large = b"x" * (module.MAX_SCRIPT_BYTES + 1)
        return Response(200, content=large, headers=JAVASCRIPT)

    example = start(FAKE_DSN, transport=httpx.MockTransport(analytics))
    async with _browser(example) as browser:
        script = await browser.get("/_lx/b.js")
    assert (script.content, script.headers["cache-control"]) == (b"", "no-store")
    assert example._asking.done()
    assert drip.sent < 100


async def test_headers_that_drip_do_not_hold_a_page(
    start: Callable[..., Example], module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No read is slow, so httpx's limits do not see it."""
    monkeypatch.setattr(module, "MAX_SCRIPT_SECONDS", 0.3)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            for _ in range(60):
                writer.write(b"x")
                await writer.drain()
                await asyncio.sleep(0.05)
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    example = start(f"http://key@127.0.0.1:{port}/api/v2/web/1/events")
    began = time.monotonic()
    async with _browser(example) as browser:
        script = await browser.get("/_lx/b.js")
    assert (script.status_code, script.content) == (200, b"")
    assert time.monotonic() - began < 2
    await example.close()
    server.close()


async def test_the_answer_to_a_post_is_not_read(start: Callable[..., Example]) -> None:
    drip = _Drip()
    example = start(
        FAKE_DSN, transport=httpx.MockTransport(lambda _: Response(200, stream=drip))
    )
    assert await _visit(example, VISITOR) == 204
    assert drip.sent == 0


async def test_the_script_is_kept_an_hour_and_asked_for_a_minute_after_a_failure(
    start: Callable[..., Example],
) -> None:
    now, asked, down = [0.0], [0], [False]

    def analytics(request: httpx.Request) -> Response:
        asked[0] += 1
        if down[0]:
            raise httpx.ConnectError("refused")
        return Response(200, content=b"script", headers=JAVASCRIPT)

    example = start(
        FAKE_DSN, transport=httpx.MockTransport(analytics), clock=lambda: now[0]
    )
    async with _browser(example) as browser:
        for at, fails, times in (
            (0, False, 1),
            (3599, False, 1),
            (3601, True, 2),
            (3660, True, 2),
            (3662, True, 3),
        ):
            now[0], down[0] = at, fails
            script = await browser.get("/_lx/b.js")
            await asyncio.wait({example._asking})
            assert (script.content, asked[0]) == (b"script", times), at
            assert script.headers["cache-control"] == "public, max-age=3600"


# ── what the site passes in ──


@pytest.mark.parametrize("address", [None, "", "unknown", "testclient"])
async def test_a_visitor_without_an_address_is_not_sent(
    start: Callable[..., Example],
    address: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request)
        return Response(204)

    example = start(
        FAKE_DSN,
        transport=httpx.MockTransport(analytics),
        visitor_address=lambda _: address,
    )
    assert await _visit(example, VISITOR) == 204
    assert sent == []
    assert "no valid visitor address" in caplog.text, (
        "both guides send a developer here"
    )


async def test_one_visitor_has_120_posts_a_minute(
    start: Callable[..., Example],
) -> None:
    now = [0.0]
    example = start(
        FAKE_DSN,
        transport=httpx.MockTransport(lambda _: Response(204)),
        clock=lambda: now[0],
    )
    codes = [await _visit(example, ATTACKER) for _ in range(121)]
    assert codes == [204] * 120 + [429]
    assert await _visit(example, VISITOR) == 204
    now[0] = 60
    assert await _visit(example, ATTACKER) == 204


@pytest.mark.parametrize(
    ("dsn", "may_count", "has_consent", "mark", "tag"),
    [
        (FAKE_DSN, True, True, 1, 1),
        (FAKE_DSN, True, False, 1, 0),
        (FAKE_DSN, False, True, 0, 0),
        ("", True, True, 0, 0),
    ],
    ids=["counted", "no-consent", "left-out", "off"],
)
def test_a_page_has_the_tag_only_when_it_may_be_counted_and_the_visitor_agreed(
    start: Callable[..., Example],
    dsn: str,
    may_count: bool,
    has_consent: bool,
    mark: int,
    tag: int,
) -> None:
    example = start(
        dsn, may_count=lambda _: may_count, has_consent=lambda _: has_consent
    )
    scope = {"type": "http", "headers": [], "app": _shop(example)}
    given = example.tag(Request(scope))
    printed = Environment(autoescape=True).from_string(HEAD.read_text())
    page = printed.render(luxanalytics_tag=given)
    assert page.count('<meta name="lx-beacon" content="/_lx/b.js">') == mark
    assert page.count('<script defer src="/_lx/b.js"></script>') == tag
    assert (given is None) == (mark == 0)
    if not mark:
        assert page.strip() == ""


@pytest.mark.parametrize(
    "dsn",
    [
        "sekret",
        "ftp://sekret@analytics.example.com/api/v2/web/42/events",
        "https://analytics.example.com/api/v2/web/sekret/events",
        "https://sekret@analytics.example.com/42",
        "https://sekret@analytics.example.com/api/v2/events/42",
        "https://sekret@analytics.example.com:99999/api/v2/web/42/events",
        "https://sekret@analytics.example.com:0/api/v2/web/42/events",
        "https://sekret@xn--zz/api/v2/web/42/events",
        "https://sekret:pw@analytics.example.com/api/v2/web/42/events",
        "https://sekret@analytics.example.com/api/v2/web/42/events?x=1",
    ],
)
def test_a_dsn_that_could_only_fail_is_refused_at_the_start_and_not_repeated(
    start: Callable[..., Example], dsn: str
) -> None:
    with pytest.raises(ValueError, match="DSN must be empty or") as refusal:
        start(dsn)
    told: BaseException | None = refusal.value
    while told is not None:
        assert "sekret" not in str(told)
        told = told.__cause__ or told.__context__


async def test_the_guides_site_and_its_test_fixture_run_as_they_are_printed(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site_code, fixture_code = re.findall(
        r"```python\n(.*?)```", GUIDE.read_text(), re.DOTALL
    )
    monkeypatch.delenv("LUXANALYTICS_DSN", raising=False)
    (tmp_path / "site_app.py").write_text(site_code)
    (tmp_path / "site_fixture.py").write_text(
        fixture_code.replace("@pytest.fixture\n", "")
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "site_app", raising=False)
    fixture = runpy.run_path(str(tmp_path / "site_fixture.py"))
    site = sys.modules["site_app"]
    monkeypatch.setitem(sys.modules, "site_app", site)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "luxanalytics_head.html").write_text(HEAD.read_text())
    site.templates.env.loader = FileSystemLoader(tmp_path / "templates")

    async def about(request: Request) -> Any:
        return site.templates.TemplateResponse(request, "luxanalytics_head.html")

    site.app.add_api_route("/about", about)
    transport = ASGITransport(app=site.app, client=(VISITOR, 40000))
    agreed = {**BROWSER, "Cookie": "consent=analytics-v2"}
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        assert "lx-beacon" not in (await browser.get("/about", headers=agreed)).text
        given = fixture["visits"]()
        passed_on = next(given)
        assert "b.js" in (await browser.get("/about", headers=agreed)).text
        declined = {**BROWSER, "Cookie": "consent=no"}
        earlier = {**BROWSER, "Cookie": "consent=analytics-v1"}
        for headers in (BROWSER, declined, earlier, agreed):
            post = await browser.post("/_lx/e", content=b"{}", headers=headers)
            assert post.status_code == 204
        assert len(passed_on) == 1, "only the one with a yes"
        assert list(given) == []
        assert "lx-beacon" not in (await browser.get("/about", headers=agreed)).text
    async with site.lifespan(site.app):
        pass


async def test_a_post_without_a_yes_that_holds_goes_no_further(
    start: Callable[..., Example],
) -> None:
    """A tab opened before the answer expired, or the policy changed, still has the script."""
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request)
        return Response(204)

    holds = [True]
    example = start(
        FAKE_DSN,
        transport=httpx.MockTransport(analytics),
        has_consent=lambda _: holds[0],
    )
    assert await _visit(example, VISITOR) == 204
    holds[0] = False
    assert await _visit(example, VISITOR) == 204
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("host", "status"), [("www.example.com", 422), ("example.com", 403)]
)
async def test_an_empty_post_tells_a_listed_host_from_one_that_is_not(
    client: AsyncClient, site: App, host: str, status: int
) -> None:
    """The onboarding page's quick check."""
    answer = await client.post(
        f"/api/v2/web/{site.project_id}/events",
        json={},
        headers={"Origin": f"https://{host}", "User-Agent": CHROME},
    )
    assert answer.status_code == status


def test_the_files_a_website_copies_say_their_license() -> None:
    assert "MIT License" in (MODULE.parent / "LICENSE").read_text()
    for file in (MODULE, HEAD, REPO / "app/static/js/beacon-consent.js"):
        top = "".join(file.read_text().splitlines(keepends=True)[:3])
        assert "SPDX-License-Identifier: MIT" in top, file


@pytest_asyncio.fixture
async def served() -> AsyncIterator[int]:
    """The app on a real socket: a sender that gives up really disconnects."""
    config = uvicorn.Config(
        create_application(), port=0, log_config=None, ws="none", lifespan="off"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    await task


async def test_a_visit_outlasts_a_redis_that_never_answers(
    db: AsyncSession,
    site: App,
    served: int,
    start: Callable[..., Example],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.read(65536):
            pass
        writer.close()

    await close_redis_client()
    hung = await asyncio.start_server(never, "127.0.0.1", 0)
    port = hung.sockets[0].getsockname()[1]
    monkeypatch.setattr(settings, "REDIS_URL", f"redis://127.0.0.1:{port}/0")
    path = f"/api/v2/web/{site.project_id}/events"
    example = start(f"http://{site.public_id}@localhost:{served}{path}")
    assert await _visit(example, VISITOR) == 204
    assert await _stored(db) == 1
    await close_redis_client()
    hung.close()


@pytest.mark.parametrize("conf", ["nginx/nginx.conf", "deploy/prod"])
def test_no_access_log_of_ours_writes_the_key(conf: str) -> None:
    path = GUIDE.parents[1] / conf
    files = [path] if path.is_file() else list(path.glob("*.conf"))
    text = "".join(file.read_text() for file in files)
    directives = re.sub(r"#.*", "", text)
    assert directives, "control: there is a configuration"
    assert not re.search(r"\$remote_user|\$http_authorization|\bcombined\b", directives)


# ── a product whose addresses hold its customers' ids ──


def _product(example: Example) -> FastAPI:
    """Routes as a product has them: routers in routers, an app of its own, files, other methods."""

    def page() -> None: ...

    stations = APIRouter()
    stations.add_api_route("/{station_id:int}", page, methods=["POST"])
    stations.add_api_route("/{name}", page, methods=["DELETE"])
    stations.add_api_route("/new", page)
    stations.add_api_route("/{station_id:int}/{page:path}", page)
    tenant = APIRouter()
    tenant.include_router(stations, prefix="/stations")
    staff = FastAPI(openapi_url=None)
    staff.add_api_route("/users/{user_id}", page)
    shop = _shop(example)
    shop.include_router(tenant, prefix="/wx/{tenant}")
    shop.add_api_route("/auth/magic/{token}", page)
    shop.add_api_route("/", page)
    shop.mount("/staff/{team}", staff)
    shop.mount("/static", StaticFiles(directory=MODULE.parent))
    return shop


@pytest.mark.parametrize("root", ["", "/app"])
@pytest.mark.parametrize(
    ("address", "name"),
    [
        ("/", "/"),
        (
            "/wx/acme/stations/42/wind/day",
            "/wx/{tenant}/stations/{station_id}/{page}",
        ),
        ("/wx/acme/stations/42/a%20b", "/wx/{tenant}/stations/{station_id}/{page}"),
        ("/wx/%7Bpage%7D/stations/42/x", "/wx/{tenant}/stations/{station_id}/{page}"),
        ("/wx/acme/stations/42", "/wx/{tenant}/stations/{station_id}"),
        ("/wx/acme/stations/new", "/wx/{tenant}/stations/new"),
        ("/auth/magic/s3cret", "/auth/magic/{token}"),
        ("/auth/magic/s3cret%3Fa=b", "/auth/magic/{token}"),
        ("/auth/magic/s3cret/more", "/{unknown}"),
        ("/staff/red/users/jane", "/staff/{team}/users/{user_id}"),
        ("/staff/red/jane", "/{unknown}"),
        ("/static/files/plan.pdf", "/static/{file}"),
        ("/jane@example.com", "/{unknown}"),
    ],
)
async def test_a_page_is_sent_by_its_route_and_never_by_its_ids(
    start: Callable[..., Example], address: str, name: str, root: str
) -> None:
    sent: list[dict[str, Any]] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(json.loads(request.content))
        return Response(204)

    example = start(
        FAKE_DSN, transport=httpx.MockTransport(analytics), pages_by_route=True
    )
    transport = ASGITransport(app=_product(example), root_path=root)
    event = {"path": root + address, "file": f"{root}/static/a.pdf", "label": "Sent"}
    other = {"path": root + address, "file": "cdn.example.com"}
    body = {"visitor_id": "v", "events": [event, other]}
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        answer = await browser.post(f"{root}/_lx/e", json=body, headers=BROWSER)
    assert answer.status_code == 204
    [post] = sent
    assert post["visitor_id"] == "v"
    assert post["events"] == [
        {"path": name, "file": "/static/{file}", "label": "Sent"},
        {"path": name, "file": "cdn.example.com"},
    ]


@pytest.mark.parametrize(
    "by_route", [False, True], ids=["control-as-it-is", "by-route"]
)
@pytest.mark.parametrize(
    "body",
    [
        b"not json /auth/magic/s3cret",
        b"[]",
        b'{"events": "s3cret"}',
        b'{"events": [{"path": 7}]}',
        b'{"events": [{"file": "/s3cret"}]}',
        b'{"events": [{"path": "/", "file": 7}]}',
        json.dumps(
            {"events": [{"path": f"/{n}" + "x" * 1999} for n in range(5)]}
        ).encode(),
        b"[" * 60_000,
    ],
)
async def test_a_post_whose_pages_cannot_be_named_goes_no_further(
    start: Callable[..., Example], body: bytes, by_route: bool
) -> None:
    sent: list[bytes] = []

    def analytics(request: httpx.Request) -> Response:
        sent.append(request.content)
        return Response(204)

    example = start(
        FAKE_DSN, transport=httpx.MockTransport(analytics), pages_by_route=by_route
    )
    async with _browser(example) as browser:
        answer = await browser.post("/_lx/e", content=body, headers=BROWSER)
    assert (answer.status_code, sent) == (204, [] if by_route else [body])


async def test_luxanalytics_keeps_a_page_by_its_route(
    client: AsyncClient, db: AsyncSession, site: App, start: Callable[..., Example]
) -> None:
    example = start(_dsn(site), pages_by_route=True)
    example._transport = client._transport
    batch = _batch()
    for event in batch["events"]:
        event["path"] = "/wx/acme/stations/42/wind"
    transport = ASGITransport(app=_product(example), client=(VISITOR, 40000))
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        await browser.post("/_lx/e", json=batch, headers=BROWSER)
    events = (await db.execute(select(Event))).scalars().all()
    assert events, "control: it is stored"
    for event in events:
        page = (event.properties or {})["screen"]
        assert page == "/wx/{tenant}/stations/{station_id}/{page}"


# ── a screen with nobody at it ──


@pytest.mark.parametrize(
    ("answer", "marks", "tags"),
    [(True, 2, 2), (False, 0, 2), ("yes", 0, 0), (None, 0, 0)],
)
def test_a_page_says_that_it_is_on_a_screen(
    start: Callable[..., Example],
    caplog: pytest.LogCaptureFixture,
    answer: object,
    marks: int,
    tags: int,
) -> None:
    """A kiosk taken for a person would be counted as one, so an answer that is neither counts nobody."""
    example = start(FAKE_DSN, is_screen=lambda _: answer)
    scope = {"type": "http", "headers": [], "app": _shop(example)}
    printed = Environment(autoescape=True).from_string(HEAD.read_text())
    page = printed.render(luxanalytics_tag=example.tag(Request(scope)))
    assert (page.count(" data-lx-screen>"), page.count('"/_lx/b.js"')) == (marks, tags)
    assert ("is_screen answers True or False" in caplog.text) is (tags == 0)


async def test_what_a_screen_shows_is_stored_without_a_visit(
    client: AsyncClient, db: AsyncSession, site: App, start: Callable[..., Example]
) -> None:
    example = start(_dsn(site))
    example._transport = client._transport
    batch = _batch()
    batch["events"] = [
        batch["events"][0] | {"type": "shown", "path": "/wall", "shown_ms": 900_000.4}
    ]
    async with _browser(example) as browser:
        await browser.post("/_lx/e", json=batch, headers=BROWSER)
    [event] = (await db.execute(select(Event))).scalars()
    assert (event.name, event.session_id) == ("screen_shown", None)
    assert event.device_id == batch["visitor_id"]
    assert (event.properties or {})["shown_ms"] == "900000"
    for table in (Visit, PageView):
        assert await db.scalar(select(func.count()).select_from(table)) == 0
