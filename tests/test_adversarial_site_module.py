"""Attacks on the module a website copies (scripts/website/luxanalytics.py) and the guide's sample site.
Each asserts the behavior that is claimed; the `control` cases show the harness works."""

import asyncio
import importlib.util
import logging
import re
import runpy
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response
from httpx import ASGITransport, AsyncClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.testclient import TestClient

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
    [code] = re.findall(r"```python\n(.*?)```", GUIDE.read_text(), re.DOTALL)
    monkeypatch.setenv("LUXANALYTICS_DSN", FAKE_DSN)
    path = tmp_path / f"{name}.py"
    path.write_text(code)
    site = runpy.run_path(str(path))
    lux = site["luxanalytics"]

    async def missing(request: Request, exc: Exception) -> Response:
        return Response(
            f"<head>{lux.tag(request)}</head>", status_code=404, media_type="text/html"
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
        return Response(lux.tag(request))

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


# ── the site's own tests and restarts ──


@pytest.mark.parametrize("runs", [1, 2], ids=["control-first", "second"])
def test_a_site_started_again_in_one_process_still_answers_204(
    module: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runs: int
) -> None:
    """`with TestClient(app)` in two tests of the site: its lifespan runs twice, on one module."""
    site = _printed_site(monkeypatch, tmp_path, "sample_site")
    site["luxanalytics"]._visitor_address = lambda _: "203.0.113.7"
    codes = []
    for _ in range(runs):
        with TestClient(site["app"], raise_server_exceptions=False) as browser:
            codes.append(browser.post("/_lx/e", content=b"{}").status_code)
    assert codes == [204] * runs


@pytest.mark.parametrize("asked", [1, 2], ids=["control-first", "second"])
def test_a_script_that_failed_is_empty_for_the_sites_own_test_client(
    start: Callable[..., Any], asked: int
) -> None:
    """A plain TestClient(app) runs every request in an event loop of its own."""

    def analytics(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    lux = start(transport=httpx.MockTransport(analytics))
    browser = TestClient(_shop(lux), raise_server_exceptions=False)
    codes = [browser.get("/_lx/b.js").status_code for _ in range(asked)]
    assert codes == [200] * asked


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


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "behind-middleware"])
async def test_visitors_who_hang_up_on_a_real_server_leave_no_error_and_no_slot(
    start: Callable[..., Any], wrapped: bool, caplog: pytest.LogCaptureFixture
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
        pool = lux._http._transport._pool.connections
        busy = [c for c in pool if not c.is_idle() and not c.is_closed()]
        await lux.close()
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
