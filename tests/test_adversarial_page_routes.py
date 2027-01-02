"""Attacks on the website module's page names by route, after the rule that no value is ever shown
(docs/adrs/007). Each asserts what is claimed; the `control` cases show the harness works."""

import ast
import asyncio
import importlib.util
import json
import logging
import random
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import PlainTextResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.convertors import CONVERTOR_TYPES, StringConvertor
from starlette.endpoints import HTTPEndpoint
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from app.models.app_model import App
from app.models.enum_model import AppKind

MODULE = Path(__file__).parents[1] / "scripts" / "website" / "luxanalytics.py"
ORIGIN = "https://www.example.com"
FAKE_DSN = "https://k3y-of-the-website@analytics.example.com/api/v2/web/1/events"
HEADERS = {"X-Real-IP": "203.0.113.77", "Origin": ORIGIN}
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
UNKNOWN = "/{unknown}"
SECRET = "s3cret-t0ken"


class Site:
    """A site with the module in it, and what left it for LuxAnalytics."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        root: str = "",
        app: Any = None,
        by_route: bool = True,
    ) -> None:
        spec = importlib.util.spec_from_file_location("luxanalytics", MODULE)
        assert spec is not None and spec.loader is not None
        self.module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "luxanalytics", self.module)
        spec.loader.exec_module(self.module)
        self.sent: list[httpx.Request] = []
        self.root = root
        self.lux = self.module.LuxAnalytics(
            FAKE_DSN,
            visitor_address=lambda request: request.headers.get("x-real-ip"),
            may_count=lambda _: True,
            has_consent=lambda _: True,
            pages_by_route=by_route,
            transport=httpx.MockTransport(self._analytics),
            clock=lambda: 0.0,
        )
        self.app = app or FastAPI(openapi_url=None)
        self.app.include_router(self.lux.router)

    def _analytics(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return httpx.Response(204)

    def page(self, path: str, app: Any = None, methods: Any = ("GET",)) -> None:
        add_page(app if app is not None else self.app, path, path, methods)

    def browser(self, origin: str = ORIGIN) -> AsyncClient:
        transport = ASGITransport(app=self.app, root_path=self.root)
        return AsyncClient(transport=transport, base_url=origin)

    async def counted(self, event: dict[str, Any], origin: str = ORIGIN) -> Any:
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
    # The tests' own client; the module logs for itself.
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)

    def run(root: str = "", app: Any = None, by_route: bool = True) -> Site:
        return Site(monkeypatch, root, app, by_route)

    return run


@pytest.fixture
def files(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<h1>home</h1>")
    (tmp_path / "app.js").write_text("1")
    (tmp_path / "report.pdf").write_text("1")
    return tmp_path


# ── where a site runs it ──


@pytest.mark.parametrize("python", [14, 13, 12, 11])
def test_the_module_is_python_for_a_sites_version(python: int) -> None:
    """The guide says 3.11, and this suite runs on a later one alone."""
    ast.parse(MODULE.read_text(), feature_version=(3, python))


@pytest.mark.parametrize("end", ["$", r"\Z"], ids=["control", "newer-starlette"])
async def test_pages_have_names_whatever_ends_starlettes_patterns(
    site: Callable[..., Site], monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    r"""Starlette 1.11.2 ends a route's pattern with \Z, where 1.7.0 has $."""
    it = site()
    ours = it.module.compile_path

    def compile_path(path: str) -> Any:
        pattern, name, convertors = ours(path)
        text = pattern.pattern.removesuffix("$").removesuffix(r"\Z")
        return re.compile(text + end), name, convertors

    monkeypatch.setattr(it.module, "compile_path", compile_path)
    stations = APIRouter()
    it.page("/{station_id}/{page}", stations)
    it.app.include_router(stations, prefix="/stations")
    it.page("/pricing")
    names = [await it.name(address) for address in ("/pricing", "/stations/42/wind")]
    assert names == ["/pricing", "/stations/{station_id}/{page}"]


# ── which route answers ──


@pytest.mark.parametrize("method", ["POST", "OPTIONS", "DELETE", "PUT", "HEAD"])
async def test_only_a_form_can_answer_with_a_page_beside_get(
    site: Callable[..., Site], method: str
) -> None:
    """A browser opens a page with GET or a form's POST. An address only DELETE answers is a 404."""
    it = site()
    it.page("/stations/{station_id}", methods=[method])
    name = "/stations/{station_id}" if method == "POST" else UNKNOWN
    async with it.browser() as browser:
        for of_a_page in ("GET", "POST"):
            answer = await browser.request(of_a_page, "/stations/42")
            assert (answer.status_code == 200) is (method == of_a_page)
    assert await it.name("/stations/42") == name


@pytest.mark.parametrize("preflight", [False, True], ids=["control", "preflight"])
async def test_a_route_for_every_preflight_takes_no_names(
    site: Callable[..., Site], files: Path, preflight: bool
) -> None:
    """`@app.options("/{rest:path}")`, as sites answer CORS by hand."""
    it = site()
    if preflight:
        it.page("/{rest:path}", methods=["OPTIONS"])
    it.page("/pricing")
    it.page("/invite/{token}/accept", methods=["POST"])
    it.app.mount("/static", StaticFiles(directory=files))
    async with it.browser() as browser:
        assert (await browser.get("/static/app.js")).status_code == 200
        assert (await browser.post("/invite/7/accept")).status_code == 200
    addresses = ("/pricing", "/static/app.js", "/invite/7/accept", "/nope")
    names = [await it.name(address) for address in addresses]
    assert names == ["/pricing", "/static/{file}", "/invite/{token}/accept", UNKNOWN]


@pytest.mark.parametrize("upload", [False, True], ids=["control", "upload"])
async def test_a_file_is_named_as_what_a_browser_gets(
    site: Callable[..., Site], files: Path, upload: bool
) -> None:
    """A file is always asked for with GET, so a route that takes its upload does not answer it."""
    it = site()
    it.page("/")
    if upload:
        it.page("/uploads/{name}", methods=["POST"])
    it.app.mount("/uploads", StaticFiles(directory=files))
    async with it.browser() as browser:
        assert (await browser.get("/uploads/report.pdf")).text == "1"
    event = {"path": "/", "file": "/uploads/report.pdf", "type": "download"}
    assert (await it.counted(event))["file"] == "/uploads/{file}"


@pytest.mark.parametrize("how", ["control", "mounts-middleware", "wrapped"])
async def test_files_behind_a_middleware_are_files(
    site: Callable[..., Site], files: Path, how: str
) -> None:
    it = site()
    static = StaticFiles(directory=files)
    if how == "control":
        it.app.mount("/static", static)
    elif how == "wrapped":
        it.app.mount("/static", GZipMiddleware(static))
    else:
        middleware = [Middleware(GZipMiddleware)]
        it.app.router.routes.append(Mount("/static", static, middleware=middleware))
    async with it.browser() as browser:
        assert (await browser.get("/static/app.js")).status_code == 200
    assert await it.name("/static/app.js") == "/static/{file}"


@pytest.mark.parametrize("nested", ["control", "mount", "included"])
async def test_a_host_inside_a_mount_answers_only_there(
    site: Callable[..., Site], nested: str
) -> None:
    it = site()
    inner = FastAPI(openapi_url=None)
    it.page("/x", inner)
    if nested == "mount":
        staff = FastAPI(openapi_url=None)
        staff.host("www.example.com", inner)
        it.app.mount("/staff", staff)
    elif nested == "included":
        router = APIRouter()
        router.host("www.example.com", inner)
        it.app.include_router(router, prefix="/staff")
    it.page("/pricing")
    async with it.browser() as browser:
        text = (await browser.get("/pricing")).text
    if nested == "included":
        assert text != "/pricing", "the host takes every address of its own here too"
        return
    assert text == "/pricing"
    assert await it.name("/pricing") == "/pricing"


async def test_a_class_answers_get_or_says_it_does_not(
    site: Callable[..., Site],
) -> None:
    class Station(HTTPEndpoint):
        async def get(self, _: Any) -> PlainTextResponse:
            return PlainTextResponse("station")

    station: Any = Station

    async def plain(_: Any) -> PlainTextResponse:
        return PlainTextResponse("plain")

    it = site()
    included = APIRouter(prefix="/own")
    included.add_route("/class/{id}", station)
    included.add_route("/plain/{id}", plain)
    it.app.include_router(included, prefix="/in")
    it.app.add_route("/class/{id}", station)
    it.app.add_route("/plain/{id}", plain)
    it.app.mount("/mounted", included)
    async with it.browser() as browser:
        for start in ("", "/in", "/mounted"):
            for kind in ("class", "plain"):
                answer = await browser.get(f"{start}/{kind}/{SECRET}")
                answered = answer.status_code == 200
                name = f"{start}/{kind}/{{id}}" if answered else UNKNOWN
                assert await it.name(f"{start}/{kind}/{SECRET}") == name, start


@pytest.mark.parametrize("prefix", ["", "/v1"])
async def test_what_an_included_router_mounts(
    site: Callable[..., Site], files: Path, prefix: str
) -> None:
    it = site()
    inner = FastAPI(openapi_url=None)
    it.page("/users/{user_id}", inner)
    router = APIRouter(prefix="/own")
    router.mount("/app/{team}", inner)
    router.mount("/files", StaticFiles(directory=files))
    it.app.include_router(router, prefix=prefix)
    async with it.browser() as browser:
        for start in (prefix, f"{prefix}/own"):
            app = f"{start}/app/red/users/jane"
            file = f"{start}/files/app.js"
            found = (await browser.get(app)).status_code == 200
            name = f"{start}/app/{{team}}/users/{{user_id}}" if found else UNKNOWN
            assert await it.name(app) == name
            found = (await browser.get(file)).status_code == 200
            assert await it.name(file) == (
                f"{start}/files/{{file}}" if found else UNKNOWN
            )


# ── a site's own convertors, and odd paths ──


@pytest.mark.parametrize(
    ("regex", "value"),
    [
        ("daily|weekly", "weekly"),
        ("(?i:daily|weekly)", "DAILY"),
        (r"[0-9]{4}-[0-9]{2}(-[0-9]{2})?", "2026-01"),
        (r"[a-z0-9]+(?:-[a-z0-9]+)*", "a-slug-7"),
        (r"(?!!)[^/]+(?=/|$)", "name"),
        (r"[^/]+\.(pdf|csv)", "a.pdf"),
        (r"([a-z])\2+", "zzz"),
    ],
)
async def test_a_sites_own_convertor(
    site: Callable[..., Site],
    monkeypatch: pytest.MonkeyPatch,
    regex: str,
    value: str,
) -> None:
    class Own(StringConvertor):
        pass

    Own.regex = regex
    monkeypatch.setitem(CONVERTOR_TYPES, "own", Own())
    it = site()
    it.page("/")
    it.page("/reports/{kind:own}")
    it.page("/reports/{kind:own}/print")
    async with it.browser() as browser:
        answer = await browser.get(f"/reports/{value}/print")
        assert answer.text == "/reports/{kind:own}/print"
        assert (await browser.get("/reports/!/print")).status_code == 404
    assert await it.name("/") == "/", "every visit of the whole site is dropped"
    assert await it.name(f"/reports/{value}") == "/reports/{kind}"
    assert await it.name(f"/reports/{value}/print") == "/reports/{kind}/print"
    assert await it.name("/reports/!/print") == UNKNOWN


async def test_a_path_with_the_signs_of_a_pattern(site: Callable[..., Site]) -> None:
    it = site()
    odd = ["/a(?P<x>b)/{id}", "/c++/{id}", "/v1.0/{id}.json", "/$/{id}", "/a|b/{id}"]
    for path in odd:
        it.page(path)
    for path in odd:
        assert await it.name(path.replace("{id}", SECRET)) == path
    assert await it.name("/v1x0/7.json") == UNKNOWN


@pytest.mark.parametrize(
    ("address", "name"),
    [
        ("/app/app/7", "/app/{id}"),
        ("/app/app", "/app"),
        ("/app", "/"),
        ("/app/", "/"),
        ("/application/7", "/application/{id}"),
        ("/app/application/7", "/application/{id}"),
        ("/app/caf%C3%A9/a%2Fb", UNKNOWN),
        ("/app/caf%C3%A9/a%3Fb%23", "/café/{id}"),
    ],
)
async def test_a_prefix_that_is_a_pages_first_word(
    site: Callable[..., Site], address: str, name: str
) -> None:
    it = site(root="/app")
    for path in ("/", "/app", "/app/{id}", "/application/{id}", "/café/{id}"):
        it.page(path)
    assert await it.name(address) == name


# ── one process, more than one app ──


async def test_a_second_app_of_the_process_has_its_own_names(
    site: Callable[..., Site],
) -> None:
    """One `luxanalytics` of the site's module, and `create_app()` once for each test of the site."""
    it = site()
    it.page("/old/{id}")
    assert await it.name("/old/7") == "/old/{id}", "control: the first app"
    it.app = FastAPI(openapi_url=None)
    it.app.include_router(it.lux.router)
    it.page("/new/{id}")
    it.lux.connect(FAKE_DSN, httpx.MockTransport(it._analytics))
    assert await it.name("/new/7") == "/new/{id}"


# ── what is sent ──


@pytest.mark.parametrize("by_route", [False, True], ids=["off", "on"])
async def test_what_goes_on_is_the_same_but_for_the_addresses(
    site: Callable[..., Site], by_route: bool
) -> None:
    it = site(by_route=by_route)
    it.page("/p/{id}")
    label = 'Añadir 😀 \\ " </script> \u2028'
    event = {"path": "/p/7", "label": label, "visible_ms": 12.5, "cls": 1e-7}
    body = json.dumps({"v": 1, "events": [event]}, ensure_ascii=False).encode()
    async with asyncio.timeout(20), it.browser() as browser:
        await browser.post("/_lx/e", content=body, headers=HEADERS)
    [post] = it.sent
    if by_route:
        named = event | {"path": "/p/{id}"}
        assert json.loads(post.content) == {"v": 1, "events": [named]}
        assert it.lux._pages != []
    else:
        assert post.content == body
        assert it.lux._pages == []


async def test_a_full_post_still_fits_luxanalytics(site: Callable[..., Site]) -> None:
    """Ten named actions and five campaign tags of a site in Japanese, in one post."""
    it = site()
    it.page("/")
    event = {"path": "/", "type": "action", "label": "購" * 100}
    first = event | {f"utm_{n}": "購" * 200 for n in range(5)}
    events = [first] + [event] * 9
    body = json.dumps({"events": events}, ensure_ascii=False).encode()
    async with asyncio.timeout(20), it.browser() as browser:
        await browser.post("/_lx/e", content=body, headers=HEADERS)
    [post] = it.sent
    assert len(post.content) <= 64 * 1024, len(body)


async def test_the_first_post_of_a_large_site(site: Callable[..., Site]) -> None:
    it = site()
    for n in range(300):
        it.page(f"/t/{{tenant}}/section-{n}/{{item}}")
    it.page("/")
    began = time.perf_counter()
    assert await it.name("/") == "/"
    took = time.perf_counter() - began
    assert took < 0.5, f"{took:.2f} s"


async def test_many_first_posts_at_once(site: Callable[..., Site]) -> None:
    it = site()
    it.page("/stations/{station_id}")
    body = {"events": [{"path": f"/stations/{SECRET}"}]}
    async with asyncio.timeout(20), it.browser() as browser:
        posts = [browser.post("/_lx/e", json=body, headers=HEADERS) for _ in range(10)]
        await asyncio.gather(*posts)
    assert len(it.sent) == 10
    for post in it.sent:
        assert json.loads(post.content)["events"][0]["path"] == "/stations/{station_id}"


# ── nothing of an address, looked for at random ──


async def test_no_piece_of_an_address_is_ever_sent(
    site: Callable[..., Site], files: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pieces = ["stations", "{a}", "{b:path}", "{c:int}", "{d}-{e}", "x"]
    bits = ["stations", "x", "7", SECRET, f"{SECRET}%2F{SECRET}", f"%3F{SECRET}", "%00"]
    async with asyncio.timeout(100):
        for seed in range(120):
            pick = random.Random(seed)
            it = site(root=pick.choice(["", "/stations"]))
            router = APIRouter()
            inner = FastAPI(openapi_url=None)
            for n in range(6):
                to = pick.choice([it.app, router, inner])
                words = [pick.choice(pieces) for _ in range(pick.randint(1, 3))]
                path = "".join(f"/{w}" for w in words)
                seen: list[str] = []

                def own(match: Any, seen: list[str] = seen, n: int = n) -> str:
                    seen.append(match[1])
                    return f"{{{match[1]}{n}{len(seen)}"

                it.page(
                    re.sub(r"\{(\w)", own, path), to, [pick.choice(["GET", "POST"])]
                )
            it.app.include_router(router, prefix=pick.choice(["", "/x", "/{org}"]))
            it.app.mount(pick.choice(["/x", "/{team}"]), inner)
            if pick.random() < 0.3:
                it.app.mount("/", StaticFiles(directory=files))
            for _ in range(10):
                address = it.root + "".join(
                    f"/{pick.choice(bits)}" for _ in range(pick.randint(1, 4))
                )
                event = await it.counted({"path": address, "file": address})
                assert event is not None, address
                assert SECRET not in json.dumps(event), address
    assert it.sent
    assert SECRET not in caplog.text


# ── what LuxAnalytics does with such a name ──


@pytest.mark.db
async def test_the_dashboard_shows_links_and_filters_a_name(
    client: AsyncClient,
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: Callable[..., Site],
) -> None:
    website = App(
        id=uuid4(),
        public_id=uuid4().hex,
        project_id="7000000000000011",
        app_id="www",
        name="Main site",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(website)
    await db.flush()
    it = site()
    it.page("/stations/{station_id}/{page}")
    it.page("/auth/magic/{token}")
    now = datetime.now(UTC) - timedelta(minutes=1)
    visit = {"visitor_id": "a" * 32, "session_id": "b" * 32, "visitor_kept": True}
    events = [
        {
            "id": uuid4().hex,
            "view_id": uuid4().hex,
            "type": "view",
            "timestamp": (now + timedelta(seconds=n)).isoformat(),
            "path": path,
            "status": 404 if "nope" in path else 200,
        }
        for n, path in enumerate(
            [f"/auth/magic/{SECRET}", "/stations/42/wind", "/stations/43/rain", "/nope"]
        )
    ]
    async with asyncio.timeout(30), it.browser() as browser:
        await browser.post("/_lx/e", json=visit | {"events": events}, headers=HEADERS)
        [post] = it.sent
        answer = await client.post(
            f"/api/v2/web/{website.project_id}/events",
            content=post.content,
            headers={"Origin": ORIGIN, "User-Agent": CHROME},
        )
        assert answer.status_code == 204, answer.text
        await db.flush()
        name = "/stations/{station_id}/{page}"
        linked = "%2Fstations%2F%7Bstation_id%7D%2F%7Bpage%7D"
        where = "/dashboard/web?app_id=www&hours=0"
        page = await dashboard_client.get(where)
        assert page.status_code == 200
        assert name in page.text and f"saw={linked}" in page.text
        assert SECRET not in page.text
        for filtered in (f"saw={linked}", "entry=%2Fauth%2Fmagic%2F%7Btoken%7D"):
            narrowed = await dashboard_client.get(f"{where}&{filtered}")
            assert narrowed.status_code == 200
            assert name in narrowed.text, filtered
        journey = await dashboard_client.get("/dashboard/journey?app_id=www&hours=0")
        assert journey.status_code == 200
        assert "{station_id}" in journey.text
        missing = await dashboard_client.get(f"{where}&missing=%2F%7Bunknown%7D")
        assert name in missing.text
