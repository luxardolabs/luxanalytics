"""A site's own server sends its visitors' posts with the website's key (docs/adrs/006): whose address is
believed, by what, and the guide's example app, run as it is printed."""

import asyncio
import base64
import gc
import logging
import os
import random
import re
import runpy
import time
import warnings
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import maxminddb
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient, Response
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis_client import close_redis_client, get_redis_client
from app.core.site_auth import know_websites
from app.core.site_sender import budget_address
from app.main import create_application, lifespan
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
ATTACKER = "203.0.113.66"
# How long the example is kept at the edge of its timeout.
SLOW_SECONDS = 8
GUIDE = Path(__file__).parents[1] / "docs" / "web-analytics.md"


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


def _shop(example: Example) -> FastAPI:
    shop = FastAPI()
    shop.include_router(example["router"])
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
    def analytics(request: httpx.Request) -> Response:
        if failure == "slow":
            raise httpx.ReadTimeout("no answer")
        raise httpx.ConnectError("refused")

    example = start("" if failure == "no-dsn" else _dsn(site))
    transport = httpx.MockTransport(analytics)
    async with AsyncClient(transport=transport) as fake:
        example["visits"].__globals__["client"] = fake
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
    start: Callable[[str], Example],
    attack: int,
) -> None:
    example = start(_dsn(site))
    example["visits"].__globals__["client"] = client
    for _ in range(attack):  # under the 120 a minute the guide calls plenty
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
    start: Callable[[str], Example],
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
    start: Callable[[str], Example], done: bool
) -> None:
    example = start("")
    await _raw(example, [(b"origin", ORIGIN.encode())], [b"{"], done=done)


async def test_a_script_in_hand_is_served_while_analytics_is_dead(
    start: Callable[[str], Example],
) -> None:
    """The copy is an hour old: one request asks for a new one, and the others do not wait for it."""
    asked, gives_up = asyncio.Event(), asyncio.Event()

    async def analytics(request: httpx.Request) -> Response:
        assert not asked.is_set(), "asked twice"
        asked.set()
        await gives_up.wait()
        raise httpx.ReadTimeout("no answer")

    example = start("https://key@analytics.example.com/api/v2/web/1/events")
    async with AsyncClient(transport=httpx.MockTransport(analytics)) as fake:
        names = example["beacon"].__globals__
        names["client"] = fake
        names["script"].update(body=b"the last one", until=0.0)
        async with _browser(example) as browser:
            first = asyncio.create_task(browser.get("/_lx/b.js"))
            await asked.wait()
            others = [await browser.get("/_lx/b.js") for _ in range(20)]
            assert not first.done(), "control: analytics had not answered yet"
            gives_up.set()
            answers = [await first, *others]
    assert {answer.content for answer in answers} == {b"the last one"}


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
    start: Callable[[str], Example],
    why: str,
) -> None:
    """The refused one's posts are counted by the server's address, and use its budget up."""
    await know_websites()
    key = "old" if why == "wrong-key" else other_site.public_id
    if why == "deactivated":
        other_site.is_active = False
        await db.flush()
    old = start(f"https://{key}@localhost/api/v2/web/{other_site.project_id}/events")
    old["visits"].__globals__["client"] = client
    for _ in range(110):
        await _visit(old, ATTACKER)
    refused = await _send(client, other_site, authorization=_basic(key))
    assert refused.status_code == 429, "control: the server's budget is spent"
    good = start(_dsn(site))
    good["visits"].__globals__["client"] = client
    for n in range(10):
        await _visit(good, f"198.51.100.{n}")
    assert await _stored(db) == 10


# ── the example's connections, over real sockets ──


def _held(client: AsyncClient) -> int:
    """Connections still busy, though every request is over."""
    transport = client._transport
    assert isinstance(transport, httpx.AsyncHTTPTransport)
    return sum(not c.is_idle() for c in transport._pool.connections)


async def _burst(example: Example, visits: int) -> None:
    async with _browser(example) as browser:
        answers = await asyncio.gather(
            *(browser.post("/_lx/e", content=b"{}") for _ in range(visits))
        )
    assert {answer.status_code for answer in answers} == {204}


async def test_no_post_queues_for_a_connection(
    site: App, start: Callable[[str], Example]
) -> None:
    """A flood while nothing is answered: a few wait, the others are let go at once."""
    gives_up = asyncio.Event()
    waiting = 0

    async def analytics(request: httpx.Request) -> Response:
        nonlocal waiting
        waiting += 1
        await gives_up.wait()
        raise httpx.ReadTimeout("no answer")

    example = start(_dsn(site))
    async with AsyncClient(transport=httpx.MockTransport(analytics)) as fake:
        example["visits"].__globals__["client"] = fake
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
    start: Callable[[str], Example],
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
    start: Callable[[str], Example], kind: str | None
) -> None:
    def analytics(request: httpx.Request) -> Response:
        return Response(
            200, content=b"Back soon", headers={"Content-Type": kind} if kind else {}
        )

    example = start("https://key@analytics.example.com/api/v2/web/1/events")
    async with AsyncClient(transport=httpx.MockTransport(analytics)) as fake:
        example["beacon"].__globals__["client"] = fake
        async with _browser(example) as browser:
            script = await browser.get("/_lx/b.js")
    assert (script.content, script.headers["cache-control"]) == (b"", "no-store")


async def test_an_analytics_as_slow_as_the_timeout_costs_no_connection(
    start: Callable[[str], Example],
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
    example = start(f"http://key@127.0.0.1:{port}/api/v2/web/1/events")
    async with AsyncClient(timeout=timeout) as client:
        example["visits"].__globals__["client"] = client
        ends = time.monotonic() + SLOW_SECONDS
        while time.monotonic() < ends:
            await _burst(example, 40)
        assert _held(client) == 0
    server.close()


async def test_connecting_as_slow_as_the_timeout_leaves_no_socket_open(
    start: Callable[[str], Example],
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
    example = start(f"http://key@127.0.0.1:{port}/api/v2/web/1/events")
    loop = asyncio.get_running_loop()
    gc.collect()
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always", ResourceWarning)
        for n in range(30):
            async with AsyncClient(timeout=timeout) as client:
                example["visits"].__globals__["client"] = client
                for wait in (0.001 * n, 0.001 * n + 0.01):
                    loop.call_later(wait, time.sleep, timeout)
                await _burst(example, 40)
        await asyncio.sleep(0.05)
        gc.collect()
    assert [str(w.message) for w in told if w.category is ResourceWarning] == []
    server.close()


async def test_an_analytics_that_never_finishes_tls_leaves_no_socket_open(
    start: Callable[[str], Example],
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
    async with AsyncClient(timeout=0.2) as client:
        example["visits"].__globals__["client"] = client
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            await _burst(example, 20)
        await asyncio.sleep(0.5)
        left = len(os.listdir("/proc/self/fd")) - before - held
    server.close()
    assert left <= 5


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
    start: Callable[[str], Example],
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
