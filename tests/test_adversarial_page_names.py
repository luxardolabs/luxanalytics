"""Attacks on the names the website module gives a product's pages (docs/adrs/007). Each asserts what is
claimed; the `control` cases show the harness works."""

import asyncio
import importlib.util
import json
import random
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.responses import PlainTextResponse
from httpx import ASGITransport, AsyncClient
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

MODULE = Path(__file__).parents[1] / "scripts" / "website" / "luxanalytics.py"
ORIGIN = "https://www.example.com"
FAKE_DSN = "https://k3y-of-the-website@analytics.example.com/api/v2/web/1/events"
HEADERS = {"X-Real-IP": "203.0.113.77", "Origin": ORIGIN}
UNKNOWN = "/{unknown}"
SECRET = "s3cret-t0ken"


class Site:
    """A site with the module in it, and what left it for LuxAnalytics."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, root: str = "", app: Any = None
    ) -> None:
        spec = importlib.util.spec_from_file_location("luxanalytics", MODULE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "luxanalytics", module)
        spec.loader.exec_module(module)
        self.sent: list[httpx.Request] = []
        self.root = root
        self.lux = module.LuxAnalytics(
            FAKE_DSN,
            visitor_address=lambda request: request.headers.get("x-real-ip"),
            may_count=lambda _: True,
            has_consent=lambda _: True,
            pages_by_route=True,
            transport=httpx.MockTransport(self._analytics),
            clock=lambda: 0.0,
        )
        self.app = app or FastAPI(openapi_url=None)
        self.app.include_router(self.lux.router)

    def _analytics(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return httpx.Response(204)

    def page(self, path: str, app: Any = None, methods: Any = ("GET",)) -> None:
        """A page that answers with the route it is."""
        add_page(app if app is not None else self.app, path, path, methods)

    def browser(self, origin: str = ORIGIN) -> AsyncClient:
        transport = ASGITransport(app=self.app, root_path=self.root)
        return AsyncClient(transport=transport, base_url=origin)

    async def counted(self, event: dict[str, Any], origin: str = ORIGIN) -> Any:
        """What LuxAnalytics gets of one event; None when the post was dropped."""
        before = len(self.sent)
        async with asyncio.timeout(20), self.browser(origin) as browser:
            answer = await browser.post(
                f"{self.root}/_lx/e",
                json={"events": [event]},
                headers=HEADERS | {"Origin": origin},
            )
        assert answer.status_code == 204
        if len(self.sent) == before:
            return None
        return json.loads(self.sent[-1].content)["events"][0]

    async def name(self, address: str, origin: str = ORIGIN) -> Any:
        event = await self.counted({"path": address}, origin)
        return event and event["path"]


def add_page(router: Any, path: str, says: str, methods: Any = ("GET",)) -> None:
    async def page() -> PlainTextResponse:
        return PlainTextResponse(says)

    router.add_api_route(path, page, methods=list(methods))


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Site]:
    def run(root: str = "", app: Any = None) -> Site:
        return Site(monkeypatch, root, app)

    return run


@pytest.fixture
def files(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<h1>home</h1>")
    (tmp_path / "app.js").write_text("1")
    return tmp_path


# ── what a site's files let through ──


async def test_control_a_mangled_link_is_unknown_without_files_at_the_root(
    site: Callable[..., Site],
) -> None:
    it = site()
    it.page("/auth/magic/{token}")
    assert await it.name(f"/auth/magic/{SECRET}") == "/auth/magic/{token}"
    assert await it.name(f"/auth/magik/{SECRET}") == UNKNOWN


async def test_a_mangled_link_is_unknown_with_files_at_the_root(
    site: Callable[..., Site], files: Path
) -> None:
    """`app.mount("/", StaticFiles(directory="dist", html=True))`, last: the usual way to serve a
    front end. No file has this name, and the site answers 404."""
    it = site()
    it.page("/auth/magic/{token}")
    it.app.mount("/", StaticFiles(directory=files, html=True))
    async with it.browser() as browser:
        assert (await browser.get(f"/auth/magik/{SECRET}")).status_code == 404
        assert (await browser.get("/app.js")).status_code == 200
    for address in ("/app.js", f"/auth/magik/{SECRET}"):
        assert await it.name(address) == "/{file}"


async def test_a_front_ends_own_pages_do_not_leave_with_their_ids(
    site: Callable[..., Site], files: Path
) -> None:
    """The well-known subclass that answers every other address with index.html."""

    class SinglePage(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Any:
            try:
                return await super().get_response(path, scope)
            except HTTPException:
                return await super().get_response("index.html", scope)

    it = site()
    it.app.mount("/", SinglePage(directory=files, html=True))
    async with it.browser() as browser:
        assert (await browser.get("/customers/jane-doe")).status_code == 200
    assert "jane-doe" not in await it.name("/customers/jane-doe")


async def test_a_page_that_answers_a_form_keeps_its_token_beside_files_at_the_root(
    site: Callable[..., Site], files: Path
) -> None:
    """A form's POST that answers with a page (an error, a "thank you") leaves the browser at its
    address. Starlette gives that POST to this route, never to the files."""
    it = site()
    it.page("/invite/{token}/accept", methods=["POST"])
    it.app.mount("/", StaticFiles(directory=files, html=True))
    async with it.browser() as browser:
        answer = await browser.post(f"/invite/{SECRET}/accept")
        assert answer.text == "/invite/{token}/accept"
    assert await it.name(f"/invite/{SECRET}/accept") == "/invite/{token}/accept"


async def test_a_page_that_answers_a_form_keeps_its_token_beside_a_general_page(
    site: Callable[..., Site],
) -> None:
    it = site()
    it.page("/invite/{token}", methods=["POST"])
    it.page("/{section}/{page}")
    async with it.browser() as browser:
        assert (await browser.post(f"/invite/{SECRET}")).text == "/invite/{token}"
    for address in ("/help/billing", f"/invite/{SECRET}"):
        assert await it.name(address) == "/{section}/{page}"


@pytest.mark.parametrize("nested", [False, True], ids=["mount", "app-in-a-mount"])
async def test_a_hidden_parameter_stays_hidden_above_a_directory_of_files(
    site: Callable[..., Site], files: Path, nested: bool
) -> None:
    """An error in a tenant's page sends the script's path by itself."""
    it = site()
    if nested:
        tenant = FastAPI(openapi_url=None)
        add_page(tenant, "/home", "home")
        tenant.mount("/static", StaticFiles(directory=files))
        it.app.mount("/t/{customer}", tenant)
        assert await it.name("/t/jane-doe/home") == "/t/{customer}/home", "control"
    else:
        it.app.mount("/t/{customer}/static", StaticFiles(directory=files))
    async with it.browser() as browser:
        assert (await browser.get("/t/jane-doe/static/app.js")).status_code == 200
    event = {"path": "/", "file": "/t/jane-doe/static/app.js", "type": "error"}
    assert (await it.counted(event))["file"] == "/t/{customer}/static/{file}"


async def test_files_behind_a_sign_in_do_not_leave_by_name(
    site: Callable[..., Site], files: Path
) -> None:
    """Nothing in the route says who may open it."""

    class SignedIn(StaticFiles):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            raise HTTPException(status_code=401)

    it = site()
    it.app.mount("/documents", SignedIn(directory=files))
    async with it.browser() as browser:
        answer = await browser.get("/documents/jane-doe/contract.pdf")
        assert answer.status_code == 401
    event = {"path": "/", "file": "/documents/jane-doe/contract.pdf"}
    assert (await it.counted(event))["file"] == "/documents/{file}"


@pytest.mark.parametrize("first", ["files", "page"])
async def test_a_file_and_a_general_page_are_told_apart_by_their_order(
    site: Callable[..., Site], files: Path, first: str
) -> None:
    it = site()
    if first == "page":
        it.page("/{page:path}")
    it.app.mount("/docs", StaticFiles(directory=files))
    it.page("/{page:path}")
    name = "/docs/{file}" if first == "files" else "/{page}"
    assert await it.name("/docs/app.js") == name


# ── which route answers ──


async def test_control_a_page_is_named_as_the_first_route_that_answers(
    site: Callable[..., Site],
) -> None:
    it = site()
    it.page("/live/today")
    it.page("/live/{station_id}")
    assert await it.name("/live/today") == "/live/today"
    assert await it.name("/live/42") == "/live/{station_id}"


async def test_a_websocket_answers_no_page(site: Callable[..., Site]) -> None:
    it = site()

    async def feed(socket: WebSocket, room: str) -> None:
        await socket.close()

    it.app.add_api_websocket_route("/live/{room}", feed)
    it.page("/live/today")
    async with it.browser() as browser:
        assert (await browser.get("/live/today")).text == "/live/today"
    assert await it.name("/live/today") == "/live/today"


@pytest.mark.parametrize("overlap", [False, True], ids=["alone", "both-have-it"])
async def test_a_page_of_an_app_on_a_host_of_its_own(
    site: Callable[..., Site], overlap: bool
) -> None:
    """Starlette's Host route. Its pages are not the main host's, even one of the same shape."""
    it = site()
    admin = FastAPI(openapi_url=None)
    add_page(admin, "/reports/{customer}", "admin")
    it.app.host("admin.example.com", admin)
    if overlap:
        it.page("/reports/{page}")
    async with it.browser("https://admin.example.com") as browser:
        assert (await browser.get("/reports/jane-doe")).text == "admin"
    name = await it.name("/reports/jane-doe", "https://admin.example.com")
    assert name == UNKNOWN
    if overlap:
        assert await it.name("/reports/week") == "/reports/{page}", "control: main host"


async def test_a_form_answered_by_a_mounted_app_has_its_routes_name(
    site: Callable[..., Site],
) -> None:
    it = site()
    staff = FastAPI(openapi_url=None)
    add_page(staff, "/users/{user_id}", "user", ["POST"])
    it.page("/members/{user_id}", methods=["POST"])
    it.app.mount("/staff", staff)
    async with it.browser() as browser:
        assert (await browser.post("/staff/users/7")).text == "user"
    assert await it.name("/members/7") == "/members/{user_id}", "control: unmounted"
    assert await it.name("/staff/users/7") == "/staff/users/{user_id}"


@pytest.mark.parametrize("address", ["/app/", "/app"])
async def test_the_home_page_behind_a_proxys_prefix(
    site: Callable[..., Site], address: str
) -> None:
    """Traefik's StripPrefix, and nginx's `location /app { proxy_pass http://site/; }`, send `/` for
    `/app`: the browser's address has no slash at its end. The control is the one with it."""
    it = site(root="/app")
    it.page("/")
    assert await it.name(address) == "/"


@pytest.mark.parametrize("names", ["control", "file", "nested"])
async def test_a_mounts_parameter_does_not_end_the_counting(
    site: Callable[..., Site], names: str, files: Path
) -> None:
    """One mount whose parameter is called `file`, or an app that repeats its mount's parameter in a
    mount of its own: both work in Starlette."""
    it = site()
    it.page("/")
    inner = FastAPI(openapi_url=None)
    add_page(inner, "/", "inner")
    address = "/previews/7/"
    if names == "nested":
        outer = FastAPI(openapi_url=None)
        outer.mount("/parts/{id}", inner)
        it.app.mount("/previews/{id}", outer)
        address = "/previews/7/parts/8/"
    else:
        it.app.mount("/previews/{%s}" % ("id" if names == "control" else "file"), inner)
    async with it.browser() as browser:
        assert (await browser.get(address)).text == "inner"
    assert await it.name("/") == "/", "every visit of the whole site is dropped"


class _Rewrites:
    """Takes `/t/{customer}` off as a prefix, and serves `/de/…` as the page without it."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/t/"):
            scope = scope | {"root_path": "/".join(scope["path"].split("/")[:3])}
        elif scope["type"] == "http" and scope["path"].startswith("/de/"):
            scope = scope | {"path": scope["path"][3:]}
        await self.app(scope, receive, send)


@pytest.mark.parametrize(
    ("post", "address", "name"),
    [
        ("", "/invoices/7", "/invoices/{invoice_id}"),
        ("/t/jane-doe", "/t/jane-doe/invoices/7", "/invoices/{invoice_id}"),
        ("", "/de/invoices/7", UNKNOWN),
    ],
    ids=["control", "customer-in-the-prefix", "language"],
)
async def test_an_address_a_middleware_rewrites_does_not_leave(
    site: Callable[..., Site], post: str, address: str, name: str
) -> None:
    it = site()
    it.page("/invoices/{invoice_id}")
    it.app.add_middleware(_Rewrites)
    async with it.browser() as browser:
        assert (await browser.get(address)).text == "/invoices/{invoice_id}"
    it.root = post
    event = await it.counted({"path": address})
    assert event["path"] == name


async def test_an_app_that_repeats_its_mounts_parameter(
    site: Callable[..., Site],
) -> None:
    it = site()
    tenant = FastAPI(openapi_url=None)
    it.page("/users/{id}", tenant)
    it.page("/{section}/{page}", tenant)
    it.app.mount("/t/{id}", tenant)
    assert await it.name("/t/7/users/jane-doe") == "/t/{id}/users/{id}"


async def test_a_host_of_its_own_in_an_included_router(
    site: Callable[..., Site],
) -> None:
    it = site()
    admin = FastAPI(openapi_url=None)
    add_page(admin, "/reports/{customer}", "admin")
    router = APIRouter()
    router.host("admin.example.com", admin)
    it.app.include_router(router)
    it.page("/reports/{page}")
    async with it.browser("https://admin.example.com") as browser:
        assert (await browser.get("/reports/jane-doe")).text == "admin"
    assert await it.name("/reports/1", "https://admin.example.com") == UNKNOWN


async def test_a_page_answered_before_the_host_route_keeps_its_name(
    site: Callable[..., Site],
) -> None:
    """Customers' own hosts as the last resort, after the site's pages: www is none of them."""
    it = site()
    it.page("/pricing")
    it.app.host("{customer}.example.com", FastAPI(openapi_url=None))
    assert await it.name("/pricing") == "/pricing"
    assert await it.name("/prices") == UNKNOWN


async def test_what_is_left_of_a_mounted_app_is_no_file(
    site: Callable[..., Site],
) -> None:
    async def opaque(scope: Any, receive: Any, send: Any) -> None:
        await PlainTextResponse("any")(scope, receive, send)

    it = site()
    it.app.mount("/staff", opaque)
    assert await it.name("/staff/jane-doe") == UNKNOWN


async def test_a_page_opened_without_the_proxy_has_its_name(
    site: Callable[..., Site],
) -> None:
    """`FastAPI(root_path="/app")`: the same process answers with and without the prefix."""
    it = site(app=FastAPI(openapi_url=None, root_path="/app"))
    it.page("/pricing")
    for address in ("/pricing", "/app/pricing"):
        assert await it.name(address) == "/pricing"


# ── a difference between the site's answer and the name, looked for at random ──


def _random_site(pick: random.Random, it: Site, files: Path) -> list[str]:
    words = ["a", "b", "new", "{x}", "{y}", "{n:int}", "{rest:path}", "{x}-{y}"]
    fresh = iter(range(10_000))

    def path(pieces: int) -> str:
        parts = []
        for _ in range(pieces):
            part = pick.choice(words)
            for old in ("x", "y", "n", "rest"):
                part = part.replace(f"{{{old}", f"{{{old}{next(fresh)}")
            parts.append(part)
        return "".join(f"/{part}" for part in parts)

    def shape(full: str) -> str:
        return full.replace(":int", "").replace(":path", "")

    def fill(router: Any, prefix: str, depth: int) -> None:
        for _ in range(pick.randint(1, 4)):
            kind = pick.random()
            if depth and kind < 0.25:
                inner = APIRouter(prefix=pick.choice(["", "/a", "/b"]))
                at = path(pick.randint(0, 1))
                fill(inner, prefix + at + inner.prefix, depth - 1)
                # FastAPI refuses an empty path in a router without a prefix.
                router.include_router(inner, prefix=at)
            elif depth and kind < 0.45 and isinstance(router, FastAPI):
                app = FastAPI(openapi_url=None, redirect_slashes=pick.random() < 0.5)
                # A whole path as a mount's own parameter takes other slashes there than here.
                at = path(1).replace(":path", "")
                fill(app, prefix + at, depth - 1)
                router.mount(at, app)
            else:
                at = path(pick.randint(1, 2)) + pick.choice(["", "", "/"])
                method = pick.choice(["GET", "GET", "POST"])
                add_page(router, at, shape(prefix + at), [method])

    fill(it.app, "", 2)
    if pick.random() < 0.2:
        it.app.mount("/files", StaticFiles(directory=files))
    # Without a line break, which Starlette's own patterns let through at an end and nowhere else.
    bits = ["a", "b", "new", "7", "q-r", "%2F", "%20", "a%2Fb", "%25", "Z%C3%A9"]
    return [
        "".join(f"/{pick.choice(bits)}" for _ in range(pick.randint(1, 4)))
        + pick.choice(["", "", "/"])
        for _ in range(25)
    ]


async def test_control_every_page_is_named_as_the_route_that_answers_it(
    site: Callable[..., Site], files: Path
) -> None:
    wrong = []
    answered = 0
    async with asyncio.timeout(100):
        for seed in range(250):
            it = site()
            addresses = _random_site(random.Random(seed), it, files)
            async with it.browser() as browser:
                for address in addresses:
                    answer = await browser.get(address)
                    if answer.status_code in (307, 405):
                        continue
                    is_page = answer.status_code == 200
                    expected = answer.text if is_page else UNKNOWN
                    if not is_page:
                        # No page to open, but a form sent there can be answered with one.
                        form = await browser.post(address)
                        expected = form.text if form.status_code == 200 else UNKNOWN
                    answered += is_page
                    name = await it.name(address)
                    assert name == UNKNOWN or name in {p.name for p in it.lux._pages}
                    if name != expected:
                        wrong.append(
                            (seed, address, answer.status_code, expected, name)
                        )
    assert answered > 500, "control: pages were answered"
    assert not wrong, f"{len(wrong)} of {answered}: {wrong[:12]}"


# ── the time one post takes from every other visitor ──


@asynccontextmanager
async def _serve(app: Any) -> AsyncIterator[str]:
    config = uvicorn.Config(app, port=0, log_config=None, ws="none", access_log=False)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    await task


async def _held(app: Any, events: list[dict[str, str]]) -> float:
    """The processor time of this post and another visitor's page, which waits for it."""
    body = json.dumps({"events": events}).encode()
    assert len(body) <= 64 * 1024
    async with (
        asyncio.timeout(100),
        _serve(app) as url,
        AsyncClient(timeout=90) as http,
    ):
        # The routes are read once, at the first post.
        warm = {"events": [{"path": "/"}]}
        await http.post(f"{url}/_lx/e", json=warm, headers=HEADERS)
        # The server runs in this process. A clock on the wall would count what else the machine does.
        began = time.process_time()
        post = asyncio.create_task(
            http.post(f"{url}/_lx/e", content=body, headers=HEADERS)
        )
        await asyncio.sleep(0.02)
        assert (await http.get(f"{url}/")).status_code == 200
        took = time.process_time() - began
        assert (await post).status_code == 204
    return took


def _full_post(start: str, piece: str, end: str) -> list[dict[str, str]]:
    """As many addresses, as long as the script's longest page, as one post may have."""
    filler = piece * (1_900 // len(piece))
    return [{"path": f"{start}{filler}{n}{end}"} for n in range(2)] * 10


@pytest.mark.parametrize("events", ["full", "one-of-60-kb"])
@pytest.mark.parametrize(
    ("route", "piece", "end"),
    [
        ("/compare/{a}-vs-{b}", "-vs-", "/"),
        ("/products/{slug}-{id}", "-", "/"),
        ("/repos/{ref:path}/blob/{file:path}/edit", "/blob/", ""),
        ("/stations/{station_id}/{page:path}", "x/", ""),
    ],
    ids=["two-names", "slug-and-id", "two-paths", "one-path"],
)
async def test_one_post_does_not_hold_every_other_visitor(
    site: Callable[..., Site], route: str, piece: str, end: str, events: str
) -> None:
    it = site()
    it.page(route)
    it.page("/")
    start = route.partition("{")[0]
    post = _full_post(start, piece, end)
    if events != "full":
        post = [{"path": start + piece * (60_000 // len(piece)) + end}]
    took = await _held(it.app, post)
    assert took < 0.25, f"one post held another visitor {took:.2f} s"


async def test_a_full_post_on_a_site_of_a_thousand_routes(
    site: Callable[..., Site],
) -> None:
    it = site()
    it.page("/")
    for n in range(1_000):
        it.page(f"/t/{{tenant}}/section-{n}/{{item}}")
    took = await _held(it.app, _full_post("/t/", "x", "/none/1"))
    assert took < 0.25, f"one post held another visitor {took:.2f} s"


# ── nothing of an address in the site's own log or its errors ──


@pytest.mark.parametrize(
    "body",
    [
        b'{"events": [{"path": "/%s\\ud800"}]}',
        b'{"events": {"/%s": 1}}',
        b'{"events": [["/%s"]]}',
        b'{"events": [{"path": ["/%s"]}]}',
        b'{"events": [{"path": "/", "file": null, "label": "/%s"}]}',
        b'{"events": [{"path": "/%s", "n": 1e999}]}',
        b'\xff\xfe{"events": [{"path": "/%s"}]}',
    ],
)
async def test_control_an_odd_post_is_no_error_and_no_log_line(
    site: Callable[..., Site], caplog: pytest.LogCaptureFixture, body: bytes
) -> None:
    it = site()
    it.page("/post/{slug}")
    async with asyncio.timeout(20), it.browser() as browser:
        content = body.replace(b"%s", SECRET.encode())
        answer = await browser.post("/_lx/e", content=content, headers=HEADERS)
    assert answer.status_code == 204
    assert SECRET not in caplog.text
    assert all(SECRET.encode() not in each.content for each in it.sent)
