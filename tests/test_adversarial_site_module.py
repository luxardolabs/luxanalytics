"""Attacks on the module a website copies (scripts/website/luxanalytics.py) and the guide's sample site.
Each asserts the behavior that is claimed; the `control` cases show the harness works."""

import asyncio
import gc
import importlib.util
import logging
import re
import runpy
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType
from typing import Any

import anyio
import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response
from httpx import ASGITransport, AsyncClient
from jinja2 import DictLoader, Environment, StrictUndefined
from starlette.middleware.base import BaseHTTPMiddleware

REPO = Path(__file__).parents[1]
GUIDE = REPO / "docs" / "web-analytics.md"
MODULE = REPO / "scripts" / "website" / "luxanalytics.py"
ORIGIN = "https://www.example.com"
FAKE_DSN = "https://k3y-of-the-website@analytics.example.com/api/v2/web/1/events"
JAVASCRIPT = {"Content-Type": "text/javascript"}


def _load(monkeypatch: pytest.MonkeyPatch, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("luxanalytics", path)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "luxanalytics", loaded)
    spec.loader.exec_module(loaded)
    return loaded


@pytest.fixture
def module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _load(monkeypatch, MODULE)


@pytest.fixture
def start(module: ModuleType) -> Callable[..., Any]:
    def run(dsn: str = FAKE_DSN, **given: Any) -> Any:
        site: dict[str, Any] = {
            # As a site behind its own proxy has it: the proxy overwrites this header.
            "visitor_address": lambda request: request.headers.get("x-real-ip"),
            "may_count": lambda _: True,
            "has_consent": lambda _: True,
            # It stands still: a minute that turns over starts every visitor's limit again.
            "clock": lambda: 0.0,
        }
        return module.LuxAnalytics(dsn, **(site | given))

    return run


@asynccontextmanager
async def _serve(app: Any, **config: Any) -> AsyncIterator[int]:
    server = uvicorn.Server(
        uvicorn.Config(
            app, port=0, log_config=None, ws="none", access_log=False, **config
        )
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    yield server.servers[0].sockets[0].getsockname()[1]
    server.should_exit = True
    await task


def _head(lux: Any, request: Request) -> str:
    """What a page's <head> gets, through the file a site copies beside its templates."""
    head = MODULE.with_name("luxanalytics_head.html").read_text()
    template = Environment(autoescape=True).from_string(head)
    return template.render(luxanalytics_tag=lux.tag(request))


def _shop(lux: Any) -> FastAPI:
    shop = FastAPI()
    shop.include_router(lux.router)
    return shop


# ── one visitor against the others ──


@pytest.mark.parametrize("line", ["control-ipv4", "ipv6-64"])
async def test_one_subscriber_line_has_120_posts_a_minute(
    start: Callable[..., Any], line: str
) -> None:
    """An IPv6 line is a /64 at least: LuxAnalytics itself counts one as one visitor."""
    lux = start(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    codes = []
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:
        for n in range(200):
            address = "203.0.113.66" if line == "control-ipv4" else f"2001:db8::{n:x}"
            answer = await browser.post(
                "/_lx/e", content=b"{}", headers={"X-Real-IP": address}
            )
            codes.append(answer.status_code)
    assert codes.count(429) == 80


async def test_one_line_does_not_take_every_place(start: Callable[..., Any]) -> None:
    """A line can have a /48 of /64s, each a visitor of its own to the limit."""
    release = asyncio.Event()
    sent: list[str] = []

    async def analytics(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["x-visitor-address"])
        await release.wait()
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics))
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:

        def post(address: str) -> asyncio.Task[httpx.Response]:
            headers = {"X-Real-IP": address}
            return asyncio.create_task(
                browser.post("/_lx/e", content=b"{}", headers=headers)
            )

        flood = [post(f"2001:db8:0:{n:x}::1") for n in range(100)]
        await asyncio.wait(flood, timeout=0.3)
        honest = post("198.51.100.1")
        await asyncio.wait({honest}, timeout=0.3)
        release.set()
        await asyncio.gather(honest, *flood)
    assert "198.51.100.1" in sent
    assert len(sent) == 11
    assert lux._sending == {}


# ── the guide's sample site ──


def _printed_site(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> dict[str, Any]:
    code, _ = re.findall(r"```python\n(.*?)```", GUIDE.read_text(), re.DOTALL)
    monkeypatch.setenv("LUXANALYTICS_DSN", FAKE_DSN)
    path = tmp_path / f"{name}.py"
    path.write_text(code)
    site = runpy.run_path(str(path))
    lux = site["luxanalytics"]

    async def missing(request: Request, exc: Exception) -> Response:
        return Response(
            f"<head>{_head(lux, request)}</head>",
            status_code=404,
            media_type="text/html",
        )

    site["app"].add_exception_handler(404, missing)
    return site


@pytest.mark.parametrize(
    ("path", "root"),
    [
        ("/confirm/s3cret", ""),  # control
        ("/Confirm/s3cret", ""),  # control
        ("//confirm/s3cret", ""),
        ("/%20confirm/s3cret", ""),
        ("/en/confirm/s3cret", ""),
        ("/reset%3Ftoken=s3cret", ""),
        ("/reset%23token=s3cret", ""),
        ("/reset%253Ftoken=s3cret", ""),
        ("/reset%2523token=s3cret", ""),
        ("/%3Fconfirm/s3cret", ""),
        ("/%23/confirm/s3cret", ""),
        ("/%3Futm_source=mail/confirm/s3cret", ""),
        ("/confirm/s3cret", "/shop"),
        ("/admin/users", "/shop"),
    ],
)
async def test_the_samples_error_page_never_has_the_tag_when_its_path_holds_a_secret(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    path: str,
    root: str,
) -> None:
    site = _printed_site(monkeypatch, tmp_path, "sample_site")
    async with _serve(site["app"], root_path=root) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"GET {path} HTTP/1.1\r\nHost: www.example.com\r\n"
            "Cookie: consent=analytics-v2\r\nConnection: close\r\n\r\n".encode()
        )
        answer = (await reader.read()).decode()
        writer.close()
    assert " 404 " in answer
    assert "b.js" not in answer


@pytest.mark.parametrize("root", ["", "/shop"])
async def test_the_tag_names_the_script_where_the_browser_finds_it(
    start: Callable[..., Any], root: str
) -> None:
    """Behind a proxy that takes a prefix off, and on a page of an app mounted in the site's."""
    lux = start()

    async def page(request: Request) -> Response:
        return Response(_head(lux, request))

    shop, inner = _shop(lux), FastAPI()
    shop.add_api_route("/page", page)
    inner.add_api_route("/page", page)
    shop.mount("/inner", inner)
    transport = ASGITransport(app=shop, root_path=root)
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        for path in ("/page", "/inner/page"):
            answer = await browser.get(root + path)
            assert answer.status_code == 200
            assert f'<script defer src="{root}/_lx/b.js"></script>' in answer.text


async def test_no_logger_at_any_level_holds_the_key_or_the_address(
    start: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    async def analytics(request: Request) -> Response:
        await request.body()
        return Response(status_code=204)

    fake = FastAPI()
    fake.add_api_route("/api/v2/web/1/events", analytics, methods=["POST"])
    with caplog.at_level(logging.DEBUG):
        async with _serve(fake) as there:
            lux = start(f"http://k3yk3y@127.0.0.1:{there}/api/v2/web/1/events")
            async with AsyncClient(
                transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
            ) as browser:
                await browser.post(
                    "/_lx/e", content=b"typed", headers={"X-Real-IP": "198.51.100.9"}
                )
            await lux.close()
    lines = [r.getMessage() for r in caplog.records]
    assert lines, "control: something is logged"
    for secret in ("k3yk3y", "azN5azN5", "198.51.100.9", "typed"):
        assert not [x for x in lines if secret in x], secret


# ── the real stack ──

ODD_ANSWERS = {
    "control-204": b"HTTP/1.1 204 No Content\r\n\r\n",
    "204-with-body": b"HTTP/1.1 204 No Content\r\nContent-Length: 5\r\n\r\nhello",
    "garbage": b"\x00\xff\x15\x03\x01 nonsense\r\n\r\n",
    "closed": b"",
    "half": b"HTTP/1.1 204 No",
    "switching": b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\n\r\n",
    "bad-gzip": b"HTTP/1.1 200 OK\r\nContent-Type: text/javascript\r\nContent-Encoding: gzip\r\nContent-Length: 4\r\n\r\nnope",
    "bad-zstd": b"HTTP/1.1 200 OK\r\nContent-Type: text/javascript\r\nContent-Encoding: zstd, br, deflate\r\nContent-Length: 4\r\n\r\nnope",
    "odd-cookie": b"HTTP/1.1 204 No Content\r\nSet-Cookie: a=b; expires=Thu, 99 Foo 99999 99:99:99 GMT; domain=\xff; max-age=x\r\n\r\n",
    "odd-type": b"HTTP/1.1 200 OK\r\nContent-Type: \xff\xfejavascript; charset=\xff\r\nContent-Length: 2\r\n\r\nok",
    "bad-chunks": b"HTTP/1.1 200 OK\r\nContent-Type: text/javascript\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\nnope",
    "status-999": b"HTTP/1.1 999 \xff\r\nContent-Length: 0\r\n\r\n",
    "redirect-odd": b"HTTP/1.1 302 x\r\nLocation: http://[::1\r\nContent-Length: 0\r\n\r\n",
}


@pytest.mark.parametrize("odd", list(ODD_ANSWERS))
async def test_no_answer_on_a_real_socket_is_an_error_of_the_sites(
    start: Callable[..., Any], odd: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        writer.write(ODD_ANSWERS[odd])
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    there = server.sockets[0].getsockname()[1]
    lux = start(f"http://key@127.0.0.1:{there}/api/v2/web/1/events")
    async with _serve(_shop(lux)) as here, AsyncClient() as browser:
        post = await browser.post(
            f"http://127.0.0.1:{here}/_lx/e",
            content=b"{}",
            headers={"X-Real-IP": "198.51.100.1"},
        )
        script = await browser.get(f"http://127.0.0.1:{here}/_lx/b.js")
    task = lux._asking
    assert (post.status_code, script.status_code) == (204, 200)
    assert task.exception() is None
    await lux.close()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    server.close()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncHTTPTransport]:
    """Every real transport made from here on, the module's among them."""
    made: list[httpx.AsyncHTTPTransport] = []
    begin = httpx.AsyncHTTPTransport.__init__

    def noted(self: httpx.AsyncHTTPTransport, *args: Any, **given: Any) -> None:
        begin(self, *args, **given)
        made.append(self)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", noted)
    return made


def _left(opened: list[httpx.AsyncHTTPTransport]) -> list[Any]:
    return [c for made in opened for c in made._pool.connections]


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "behind-middleware"])
async def test_visitors_who_hang_up_on_a_real_server_leave_no_error_and_no_slot(
    start: Callable[..., Any],
    wrapped: bool,
    caplog: pytest.LogCaptureFixture,
    opened: list[httpx.AsyncHTTPTransport],
) -> None:
    async def analytics(request: Request) -> Response:
        await request.body()
        await asyncio.sleep(0.3)
        return Response(status_code=204)

    async def passes(request: Request, call_next: Any) -> Any:
        return await call_next(request)

    fake = FastAPI()
    fake.add_api_route("/api/v2/web/1/events", analytics, methods=["POST"])
    async with _serve(fake) as there:
        lux = start(f"http://key@127.0.0.1:{there}/api/v2/web/1/events")
        shop = _shop(lux)
        if wrapped:
            shop.add_middleware(BaseHTTPMiddleware, dispatch=passes)
            shop.add_middleware(BaseHTTPMiddleware, dispatch=passes)
        async with _serve(shop) as here:
            for body in (b"{}", b"{"):  # the whole body, and half of it
                for n in range(60):
                    _, writer = await asyncio.open_connection("127.0.0.1", here)
                    writer.write(
                        b"POST /_lx/e HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n"
                        + f"X-Real-IP: 198.51.100.{n}\r\n\r\n".encode()
                        + body
                    )
                    await writer.drain()
                    await asyncio.sleep(0.002)
                    writer.close()
            await asyncio.sleep(1.5)
            under_way = dict(lux._sending)
        busy = _left(opened)
        await lux.close()
    assert opened, "control: real connections were made"
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert (under_way, busy, errors) == ({}, [], [])


async def test_a_429_before_the_body_leaves_the_connection_usable(
    start: Callable[..., Any],
) -> None:
    lux = start(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    async with (
        _serve(_shop(lux)) as here,
        AsyncClient(limits=httpx.Limits(max_connections=1)) as browser,
    ):
        codes = [
            (
                await browser.post(
                    f"http://127.0.0.1:{here}/_lx/e",
                    content=b"x" * 60_000,
                    headers={"X-Real-IP": "198.51.100.1"},
                )
            ).status_code
            for _ in range(140)
        ]
    assert codes == [204] * 120 + [429] * 20


@pytest.mark.parametrize(
    ("attacker", "honest"),
    [
        ("203.0.113.66", "198.51.100.1"),  # control
        ("::ffff:203.0.113.66", "::ffff:198.51.100.1"),
        ("64:ff9b::203.0.113.66", "64:ff9b::198.51.100.1"),
        # One Teredo server, two clients: the last 32 bits are the client's address, inverted.
        ("2001:0:c000:201:0:1:34ff:8ebd", "2001:0:c000:201:0:1:39cc:9bfe"),
    ],
    ids=["control-ipv4", "mapped", "nat64", "teredo"],
)
async def test_one_visitor_does_not_use_up_anothers_limit(
    start: Callable[..., Any], attacker: str, honest: str
) -> None:
    lux = start(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:

        async def post(address: str) -> int:
            headers = {"X-Real-IP": address}
            answer = await browser.post("/_lx/e", content=b"{}", headers=headers)
            return answer.status_code

        codes = [await post(attacker) for _ in range(130)]
        assert codes.count(429) == 10
        assert await post(honest) == 204


async def test_a_6to4_site_is_one_visitor_whatever_network_it_names(
    start: Callable[..., Any],
) -> None:
    """Its IPv4 address gives it a /48, so 65,536 networks."""
    lux = start(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    codes = []
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:
        for n in range(130):
            headers = {"X-Real-IP": f"2002:cb00:7142:{n:x}::1"}
            answer = await browser.post("/_lx/e", content=b"{}", headers=headers)
            codes.append(answer.status_code)
    assert codes.count(429) == 10


# ── stopping, and starting again ──


@pytest.mark.parametrize("runs", [1, 2], ids=["control-first", "second"])
async def test_a_site_started_again_in_one_process_still_answers_204(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runs: int
) -> None:
    """Two tests of the site, each with its lifespan, on one module."""
    site = _printed_site(monkeypatch, tmp_path, "sample_site")
    site["luxanalytics"]._visitor_address = lambda _: "203.0.113.7"
    site["luxanalytics"]._has_consent = lambda _: True
    transport = ASGITransport(app=site["app"], raise_app_exceptions=False)
    codes = []
    for _ in range(runs):
        async with (
            site["lifespan"](site["app"]),
            AsyncClient(transport=transport, base_url=ORIGIN) as browser,
        ):
            codes.append((await browser.post("/_lx/e", content=b"{}")).status_code)
    assert codes == [204] * runs


@pytest.mark.parametrize("asked", [1, 2], ids=["control-first", "second"])
def test_a_script_that_failed_is_empty_in_the_next_event_loop_too(
    start: Callable[..., Any], asked: int
) -> None:
    """A site's own synchronous tests run each request in an event loop of its own."""

    def analytics(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    lux = start(transport=httpx.MockTransport(analytics))

    async def script() -> int:
        transport = ASGITransport(app=_shop(lux), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
            return (await browser.get("/_lx/b.js")).status_code

    assert [asyncio.run(script()) for _ in range(asked)] == [200] * asked


async def test_close_ends_the_request_for_the_script(start: Callable[..., Any]) -> None:
    async def analytics(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics))
    lux._script = b"the last one"
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:
        await browser.get("/_lx/b.js")
    assert not lux._asking.done(), "control: it is under way"
    await asyncio.wait_for(lux.close(), 2)
    assert lux._asking.done()


async def test_a_real_stop_with_posts_under_way_has_no_error(
    start: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    async def slow(request: Request) -> Response:
        await request.body()
        await asyncio.sleep(1)
        return Response(status_code=204)

    fake = FastAPI()
    fake.add_api_route("/api/v2/web/1/events", slow, methods=["POST"])
    fake.add_api_route("/static/js/beacon.js", slow, methods=["GET"])
    async with _serve(fake) as there:
        lux = start(f"http://key@127.0.0.1:{there}/api/v2/web/1/events")
        lux._script = b"the last one"

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> AsyncIterator[None]:
            yield
            await lux.close()

        shop = FastAPI(lifespan=lifespan)
        shop.include_router(lux.router)
        async with AsyncClient() as browser:
            async with _serve(shop) as here:
                posts = [
                    asyncio.create_task(
                        browser.post(
                            f"http://127.0.0.1:{here}/_lx/e",
                            content=b"{}",
                            headers={"X-Real-IP": f"198.51.100.{n}"},
                        )
                    )
                    for n in range(10)
                ]
                await browser.get(f"http://127.0.0.1:{here}/_lx/b.js")
                await asyncio.sleep(0.3)
            codes = [(await post).status_code for post in posts]
    assert codes == [204] * 10
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("routes", ["in-the-site", "in-the-named-mount"])
@pytest.mark.parametrize("root", ["", "/", "/shop"])
@pytest.mark.parametrize("link", ["/fr/page", "/%5Cevil.example/page", "/fr/missing"])
async def test_the_scripts_address_holds_nothing_of_the_visitors_link(
    start: Callable[..., Any],
    link: str,
    root: str,
    routes: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A browser reads `/\\evil.example` as another host, and would run its script on this site."""
    lux = start()

    async def page(request: Request) -> Response:
        return Response(_head(lux, request))

    async def missing(request: Request, exc: Exception) -> Response:
        return Response(_head(lux, request), status_code=404)

    site, pages = FastAPI(), FastAPI()
    (site if routes == "in-the-site" else pages).include_router(lux.router)
    pages.add_api_route("/page", page)
    pages.add_exception_handler(404, missing)
    site.mount("/{lang}", pages, name="pages")
    async with _serve(site, root_path=root) as port, AsyncClient() as browser:
        printed = (await browser.get(f"http://127.0.0.1:{port}{link}")).text
    # A router that is not in the outermost app is a mistake: nothing is counted, and the log says so.
    right = [f"{root.rstrip('/')}/_lx/b.js"] * 2 if routes == "in-the-site" else []
    assert re.findall(r'(?:src|content)="([^"]+)"', printed) == right
    assert ("not in the outermost app" in caplog.text) is (not right)


# ── the limits, at their edges ──


async def test_a_body_past_the_limit_is_refused_while_it_still_arrives(
    start: Callable[..., Any],
) -> None:
    taken = 0
    sent: list[Any] = []

    async def receive() -> Any:
        nonlocal taken
        taken += 1
        return {"type": "http.request", "body": b"x" * 16_384, "more_body": taken < 100}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/_lx/e",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"x-real-ip", b"198.51.100.1")],
    }
    await _shop(start())(scope, receive, send)
    assert (sent[0]["status"], taken) == (413, 5)


def test_who_is_one_visitor_and_who_is_one_line(module: ModuleType) -> None:
    def same(one: str, other: str, prefix: int) -> bool:
        return bool(module._network(one, prefix) == module._network(other, prefix))

    assert same("2001:db8:1:1::1", "2001:db8:1:1::2", 64)
    assert not same("2001:db8:1:1::1", "2001:db8:1:2::1", 64)
    assert same("2001:db8:1:1::1", "2001:db8:1:2::1", 48)
    assert not same("2001:db8:1:1::1", "2001:db8:2:1::1", 48)
    assert same("fe80::1%eth0", "fe80::1%eth1", 64)


def test_the_table_of_visitors_does_not_grow_past_its_limit(
    start: Callable[..., Any], module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "MAX_VISITORS_COUNTED", 5)
    lux = start(clock=lambda: 0.0)
    for n in range(20):
        lux._over_limit(f"198.51.100.{n}")
    assert len(lux._posts) == 5


async def test_an_empty_answer_does_not_replace_the_script_in_hand(
    start: Callable[..., Any],
) -> None:
    lux = start(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, headers=JAVASCRIPT))
    )
    lux._script = b"the last one"
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:
        await browser.get("/_lx/b.js")
        await asyncio.wait({lux._asking})
        assert (await browser.get("/_lx/b.js")).content == b"the last one"


@pytest.mark.parametrize("path", ["/people/administrator", "/badminton"])
async def test_a_page_whose_name_only_holds_the_admins_is_counted(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
) -> None:
    site = _printed_site(monkeypatch, tmp_path, "sample_site")
    transport = ASGITransport(app=site["app"])
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        answer = await browser.get(path, headers={"Cookie": "consent=analytics-v2"})
    assert "b.js" in answer.text


# ── whose yes it is ──


@pytest.mark.parametrize("name", ["visitor_address", "may_count", "has_consent"])
def test_an_async_function_is_refused_at_the_start(
    start: Callable[..., Any], name: str
) -> None:
    """Calling it gives a coroutine, which is true: a no would count as a yes."""

    async def says_no(_: Request) -> bool:
        return False

    with pytest.raises(TypeError, match="not async"):
        start(**{name: says_no})


@pytest.mark.parametrize("answer", ["no", 1, object()])
async def test_only_true_is_a_yes(start: Callable[..., Any], answer: object) -> None:
    sent: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics), has_consent=lambda _: answer)
    transport = ASGITransport(app=_shop(lux))
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        headers = {"X-Real-IP": "198.51.100.1"}
        await browser.post("/_lx/e", content=b"{}", headers=headers)
    page = Request({"type": "http", "headers": [], "app": _shop(lux)})
    assert (lux.tag(page).counted, sent) == (False, [])


async def test_without_a_yes_neither_the_limit_nor_the_body_is_touched(
    start: Callable[..., Any],
) -> None:
    lux = start(has_consent=lambda _: False)
    sent: list[Any] = []

    async def receive() -> Any:
        raise AssertionError("the body was asked for")

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/_lx/e",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"x-real-ip", b"198.51.100.1")],
    }
    shop = _shop(lux)
    for _ in range(121):
        await shop(dict(scope), receive, send)
    codes = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert codes == [204] * 121
    assert lux._posts == {}


# ── starting afresh, and pages made in odd places ──


async def test_starting_afresh_with_a_post_and_the_script_under_way_is_no_error(
    start: Callable[..., Any],
) -> None:
    under_way, goes_on = asyncio.Semaphore(0), asyncio.Event()

    async def analytics(request: httpx.Request) -> httpx.Response:
        under_way.release()
        await goes_on.wait()
        if request.method == "POST":
            return httpx.Response(204)
        return httpx.Response(200, content=b"old script", headers=JAVASCRIPT)

    lux = start(transport=httpx.MockTransport(analytics))
    transport = ASGITransport(app=_shop(lux), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        headers = {"X-Real-IP": "198.51.100.1"}
        post = asyncio.create_task(
            browser.post("/_lx/e", content=b"{}", headers=headers)
        )
        script = asyncio.create_task(browser.get("/_lx/b.js"))
        for _ in range(2):
            await asyncio.wait_for(under_way.acquire(), 2)
        lux.connect("")
        goes_on.set()
        assert (await post).status_code == 204
        assert (await script).content == b""
        assert (await browser.get("/_lx/b.js")).content == b""
    assert lux._sending == {}


def test_a_page_made_outside_the_sites_app_is_made(start: Callable[..., Any]) -> None:
    """By a maintenance page wrapped around the app, or a 500 page that is given nothing."""
    assert start().tag(Request({"type": "http", "headers": []})) is None
    head = MODULE.with_name("luxanalytics_head.html").read_text()
    environment = Environment(
        autoescape=True, undefined=StrictUndefined, loader=DictLoader({"h": head})
    )
    page = environment.from_string('{% include "h" %}PAGE').render()
    assert page.strip() == "PAGE"


@pytest.mark.parametrize("kind", ["plain", "lambda-around-async", "async-call"])
async def test_a_page_counts_only_when_the_site_says_true(
    start: Callable[..., Any], kind: str
) -> None:
    """What an async function gives is a coroutine, which is no answer."""

    async def says_no(_: Request) -> bool:
        return False

    class Asks:
        async def __call__(self, _: Request) -> bool:
            return False

    given: list[Any] = []

    def kept(function: Callable[[Request], Any]) -> Callable[[Request], Any]:
        def ask(request: Request) -> Any:
            given.append(function(request))
            return given[-1]

        return ask

    functions: dict[str, Callable[[Request], Any]] = {
        "plain": lambda _: False,
        "lambda-around-async": says_no,
        "async-call": Asks(),
    }
    lux = start(may_count=kept(functions[kind]))
    page = Request({"type": "http", "headers": [], "app": _shop(lux)})
    assert lux.tag(page) is None
    for answer in given:
        if asyncio.iscoroutine(answer):
            answer.close()


async def test_nothing_of_the_requests_context_goes_along(
    start: Callable[..., Any],
) -> None:
    """Tracing keeps the site's user in the context, and adds it to what httpx sends."""
    user: ContextVar[str | None] = ContextVar("user", default=None)
    seen: list[tuple[str, str | None]] = []

    def analytics(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, user.get()))
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics))
    transport = ASGITransport(app=_shop(lux))
    user.set("jane@example.com")
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        await browser.get("/_lx/b.js")
        headers = {"X-Real-IP": "198.51.100.1"}
        await browser.post("/_lx/e", content=b"{}", headers=headers)
    assert seen == [("GET", None), ("POST", None)]


async def test_starting_afresh_keeps_nothing_of_before(
    start: Callable[..., Any],
) -> None:
    asked = 0

    def analytics(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += request.method == "GET"
        return httpx.Response(200, content=b"script", headers=JAVASCRIPT)

    fake = httpx.MockTransport(analytics)
    lux = start(transport=fake, clock=lambda: 0.0)
    transport = ASGITransport(app=_shop(lux))
    headers = {"X-Real-IP": "198.51.100.1"}
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        for _ in range(2):
            for _ in range(120):
                post = await browser.post("/_lx/e", content=b"{}", headers=headers)
                assert post.status_code == 204
            assert (await browser.get("/_lx/b.js")).content == b"script"
            lux.connect(FAKE_DSN, fake)
        lux.connect("")
        assert (await browser.get("/_lx/b.js")).content == b""
    assert asked == 2


# ── a request the site cancels ──


class CancelsOnHangUp:
    """A middleware some sites have: a visitor who left costs no more work."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        queue: asyncio.Queue[Any] = asyncio.Queue()
        handler = asyncio.create_task(self.app(scope, queue.get, send))

        async def poll() -> None:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    handler.cancel()
                    return
                await queue.put(message)

        polling = asyncio.create_task(poll())
        try:
            await handler
        except asyncio.CancelledError:
            pass
        finally:
            polling.cancel()


class TimesOut:
    """A limit on every request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            with anyio.fail_after(0.1):
                await self.app(scope, receive, send)
        except TimeoutError:
            await Response(status_code=504)(scope, receive, send)


async def _passes(request: Request, call_next: Any) -> Any:
    return await call_next(request)


@pytest.mark.parametrize("cancels", [None, CancelsOnHangUp, TimesOut])
async def test_cancelled_requests_lose_no_connection(
    start: Callable[..., Any], cancels: Any, opened: list[httpx.AsyncHTTPTransport]
) -> None:
    """One visitor's 110 posts, under the limit of 120, then another visitor's."""
    arrived: list[str] = []

    async def analytics(request: Request) -> Response:
        await request.body()
        arrived.append(request.headers["x-visitor-address"])
        await asyncio.sleep(0.3)
        return Response(status_code=204)

    fake = FastAPI()
    fake.add_api_route("/api/v2/web/1/events", analytics, methods=["POST"])
    async with _serve(fake) as there:
        lux = start(f"http://key@127.0.0.1:{there}/api/v2/web/1/events")
        shop = _shop(lux)
        shop.add_middleware(BaseHTTPMiddleware, dispatch=_passes)
        if cancels is not None:
            shop.add_middleware(cancels)
        async with _serve(shop) as here:

            async def post(address: str, stays: float) -> None:
                _, writer = await asyncio.open_connection("127.0.0.1", here)
                writer.write(
                    b"POST /_lx/e HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n"
                    + f"X-Real-IP: {address}\r\n\r\n{{}}".encode()
                )
                await writer.drain()
                await asyncio.sleep(stays)
                writer.close()

            for _ in range(11):
                await asyncio.gather(*(post("203.0.113.66", 0.15) for _ in range(10)))
                await asyncio.sleep(0.25)
            await asyncio.sleep(0.5)
            lost = _left(opened)
            places = dict(lux._sending)
            await post("198.51.100.1", 1)
        await lux.close()
    # On a busy machine some hang up before the site has read them.
    assert arrived.count("203.0.113.66") >= 20, "control: the posts went out"
    assert (places, len(lost), "198.51.100.1" in arrived) == ({}, 0, True)


async def _cancelled_posts(lux: Any, posts: int) -> None:
    """Requests from one visitor, each cancelled while its post is under way."""
    transport = ASGITransport(app=_shop(lux))
    async with AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        for _ in range(posts):
            request = asyncio.create_task(
                browser.post(
                    "/_lx/e", content=b"{}", headers={"X-Real-IP": "198.51.100.1"}
                )
            )
            await asyncio.sleep(0.02)
            request.cancel()
            await asyncio.wait({request})


async def test_a_visitor_who_hangs_up_keeps_the_place_until_the_post_ends(
    start: Callable[..., Any],
) -> None:
    answers = asyncio.Event()
    begun: list[None] = []

    async def analytics(_: httpx.Request) -> httpx.Response:
        begun.append(None)
        await answers.wait()
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics))
    await _cancelled_posts(lux, 15)
    assert (len(begun), sum(lux._sending.values())) == (10, 10)
    answers.set()
    await lux.close()
    assert (lux._sending, lux._under_way) == ({}, set())


@pytest.mark.parametrize(("takes", "arrives"), [(0.3, True), (60, False)])
async def test_close_waits_for_the_posts_under_way_but_not_for_long(
    module: ModuleType,
    start: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    takes: float,
    arrives: bool,
) -> None:
    monkeypatch.setattr(module, "MAX_CLOSE_SECONDS", 1.0)
    answered: list[None] = []

    async def analytics(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(takes)
        answered.append(None)
        return httpx.Response(204)

    lux = start(transport=httpx.MockTransport(analytics))
    await _cancelled_posts(lux, 1)
    assert lux._under_way, "control: a post is under way"
    await asyncio.wait_for(lux.close(), 3)
    assert (bool(answered), lux._under_way, lux._sending) == (arrives, set(), {})


# ── what each post has for itself ──


class SlowServer:
    """A LuxAnalytics on a real socket, which knows which connections are still open."""

    def __init__(self) -> None:
        self.drips = False
        self.open = 0
        self.arrived: list[str] = []

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.open += 1
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").lower()
            self.arrived += re.findall(r"x-visitor-address: (\S+)", head)
            writer.write(b"HTTP/1.1 204 No Content\r\n")
            while self.drips:
                writer.write(b"X-A: b\r\n")
                await writer.drain()
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.05)
            writer.write(b"\r\n")
            await reader.read()
        except OSError, asyncio.IncompleteReadError:
            pass
        finally:
            self.open -= 1
            writer.close()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[str]:
        server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        yield f"http://key@127.0.0.1:{port}/api/v2/web/1/events"
        server.close()


@pytest.mark.parametrize("drips", [False, True], ids=["control", "drips"])
async def test_an_answer_that_drips_gives_its_place_back(
    module: ModuleType,
    start: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    drips: bool,
) -> None:
    """Each read is quick, so only a limit on the whole ends it."""
    monkeypatch.setattr(module, "MAX_ANSWER_SECONDS", 3.0)
    fake = SlowServer()
    fake.drips = drips
    async with fake.running() as dsn:
        lux = start(dsn)
        async with AsyncClient(
            transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
        ) as browser:

            async def post(address: str) -> int:
                headers = {"X-Real-IP": address}
                answer = await browser.post("/_lx/e", content=b"{}", headers=headers)
                return answer.status_code

            posts = [post(f"198.51.{n}.1") for n in range(50)]
            codes = await asyncio.wait_for(asyncio.gather(*posts), 15)
            assert len(fake.arrived) == 50, "control: every place was taken"
            assert await asyncio.wait_for(post("203.0.113.9"), 15) == 204
        await asyncio.sleep(0.2)
        assert (set(codes), lux._sending, fake.open) == ({204}, {}, 0)
        assert "203.0.113.9" in fake.arrived


@pytest.mark.parametrize("then", ["nothing", "afresh", "closes-first"])
async def test_every_post_arrives_and_leaves_no_connection(
    start: Callable[..., Any], caplog: pytest.LogCaptureFixture, then: str
) -> None:
    """Started afresh while a post is under way, or a post that comes while the site stops."""
    fake = SlowServer()
    async with fake.running() as dsn:
        lux = start(dsn)
        async with AsyncClient(
            transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
        ) as browser:

            def post(address: str) -> asyncio.Task[httpx.Response]:
                headers = {"X-Real-IP": address}
                return asyncio.create_task(
                    browser.post("/_lx/e", content=b"{}", headers=headers)
                )

            first = post("198.51.100.1")
            await asyncio.sleep(0.03)
            if then == "afresh":
                lux.connect(dsn)
            closing = asyncio.create_task(lux.close())
            if then == "closes-first":
                await asyncio.sleep(0.01)
            second = post("198.51.100.2")
            codes = [(await first).status_code, (await second).status_code]
            await closing
        await asyncio.sleep(0.2)
        assert (codes, lux._under_way, fake.open) == ([204, 204], set(), 0)
    assert sorted(fake.arrived) == ["198.51.100.1", "198.51.100.2"]
    assert "did not reach" not in caplog.text


@pytest.mark.parametrize("debug", [False, True])
async def test_a_post_that_raises_tells_the_log_no_key_and_no_visitor(
    start: Callable[..., Any], caplog: pytest.LogCaptureFixture, debug: bool
) -> None:
    def analytics(_: httpx.Request) -> httpx.Response:
        raise RuntimeError("unexpected")

    loop = asyncio.get_running_loop()
    loop.set_debug(debug)
    lux = start(transport=httpx.MockTransport(analytics))
    async with AsyncClient(
        transport=ASGITransport(app=_shop(lux)), base_url=ORIGIN
    ) as browser:
        headers = {"X-Real-IP": "198.51.100.9"}
        answer = await browser.post("/_lx/e", content=b"{}", headers=headers)
    await asyncio.sleep(0)
    gc.collect()
    loop.set_debug(False)
    assert (answer.status_code, lux._sending, lux._under_way) == (204, {}, set())
    lines = [logging.Formatter().format(record) for record in caplog.records]
    assert [x for x in lines if "never retrieved" in x], "control: it is logged"
    for secret in ("k3y-of-the-website", "azN5LW9m", "198.51.100.9"):
        assert not [x for x in lines if secret in x], secret
