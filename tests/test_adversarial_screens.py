"""Attacks on screens counted apart from people (docs/adrs/008). Each says what should hold."""

import asyncio
import html
import importlib.util
import json
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import AsyncClient, Response
from jinja2 import Environment
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_model import App
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import last_hours

pytestmark = pytest.mark.db

SITE = "www"
PROJECT = "7000000000000001"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
BOUND = 90
REPO = Path(__file__).parents[1]


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id=uuid4().hex,
        project_id=PROJECT,
        app_id=SITE,
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


def _event(kind: str, path: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": uuid4().hex,
        "type": kind,
        "view_id": uuid4().hex,
        "timestamp": datetime.now(UTC).isoformat(),
        "path": path,
        **fields,
    }


async def _post(client: AsyncClient, *events: dict[str, Any], **batch: Any) -> Response:
    async with asyncio.timeout(BOUND):
        return await client.post(
            f"/api/v2/web/{PROJECT}/events",
            json={
                "visitor_id": "a" * 32,
                "visitor_kept": True,
                "session_id": "b" * 32,
                "screen_resolution": "1920x1080",
                "locale": "de-DE",
                "timezone": "Europe/Berlin",
                "events": list(events),
                **batch,
            },
            headers={"User-Agent": CHROME, "Origin": "https://www.example.com"},
        )


async def _shown_at(
    db: AsyncSession, at: datetime, screen: str = "k1", path: str = "/wall"
) -> None:
    db.add(
        Event(
            app_id=SITE,
            name="screen_shown",
            timestamp=at,
            received_at=at,
            device_id=screen,
            platform="web",
            properties={"screen": path, "view_id": uuid4().hex, "shown_ms": "900000"},
        )
    )
    await db.flush()


def _chart(page: str) -> dict[str, Any]:
    found = re.search(
        r'id="web-screens-chart".*?data-chart-config=\'(.*?)\'', page, re.S
    )
    assert found, "the page has no screens chart"
    config: dict[str, Any] = json.loads(html.unescape(found[1]))
    return config


# ── the card ──


@pytest.mark.parametrize("days_ago", [100, 260])
async def test_the_chart_of_all_time_reaches_today(
    db: AsyncSession, site: App, days_ago: int
) -> None:
    now = datetime.now(UTC) - timedelta(seconds=5)
    await _shown_at(db, now - timedelta(days=days_ago))
    await _shown_at(db, now)
    shown = await WebAnalyticsCoreService(db).screens_shown(last_hours(SITE, 0))
    assert shown is not None
    last, screens = shown.days[-1]
    assert (now - last < timedelta(days=7), screens) == (True, 1), "this week's point"


@pytest.mark.parametrize("days", [1, 2])
async def test_a_chart_is_drawn_from_two_days_on(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, days: int
) -> None:
    """One day is one point, and a time axis around one point counts milliseconds."""
    noon = datetime.now(UTC).replace(hour=12) - timedelta(days=3)
    for back in range(days):
        await _shown_at(db, noon - timedelta(days=back))
    first = (noon - timedelta(days=days - 1)).date()
    page = await dashboard_client.get(
        f"/dashboard/web?app_id={SITE}&from={first}&to={noon.date()}"
    )
    assert "1 screen showed pages for" in page.text
    assert ("web-screens-chart" in page.text) == (days > 1)
    if days > 1:
        scales = _chart(page.text)["options"]["scales"]
        assert scales["x"]["time"]["unit"] == "day"
        assert scales["y"]["ticks"]["precision"] == 0, "there is no half a screen"


# ── figures about people ──


# ── the site's module, and the guide ──


def _tag(**given: Any) -> Any:
    spec = importlib.util.spec_from_file_location(
        "a_site_luxanalytics", REPO / "scripts" / "website" / "luxanalytics.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    functions: dict[str, Any] = {
        "visitor_address": lambda _: "203.0.113.7",
        "may_count": lambda _: True,
        "has_consent": lambda _: True,
    }
    example = module.LuxAnalytics(
        "https://k3y@analytics.example.com/api/v2/web/1/events", **(functions | given)
    )
    shop = FastAPI()
    shop.include_router(example.router)
    headers = [(b"cookie", b"kiosk=1; consent=yes")]
    return example.tag(Request({"type": "http", "headers": headers, "app": shop}))


@pytest.mark.parametrize("name", ["has_consent", "may_count", "is_screen"])
def test_an_answer_that_is_not_true_counts_nobody(name: str) -> None:
    """The site developer's `lambda request: request.cookies.get("kiosk")`. For the older two it
    leaves the page out; here the kiosk must not become a person."""
    tag = _tag(**{name: lambda request: request.cookies.get("kiosk")})
    assert tag is None or not tag.counted or tag.screen


@pytest.mark.parametrize(
    ("answer", "marks", "tags"),
    [(True, 2, 2), (False, 0, 2), ("yes", 0, 0), (None, 0, 0)],
)
def test_a_page_says_that_it_is_on_a_screen(
    caplog: pytest.LogCaptureFixture, answer: object, marks: int, tags: int
) -> None:
    """A kiosk taken for a person would be counted as one, so an answer that is neither counts nobody."""
    head = REPO / "scripts" / "website" / "luxanalytics_head.html"
    printed = Environment(autoescape=True).from_string(head.read_text())
    page = printed.render(luxanalytics_tag=_tag(is_screen=lambda _: answer))
    assert (page.count(" data-lx-screen>"), page.count('"/_lx/b.js"')) == (marks, tags)
    assert ("is_screen answers True or False" in caplog.text) is (tags == 0)


async def test_what_a_screen_shows_is_stored_without_a_visit(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    answer = await _post(client, _event("shown", "/wall", shown_ms=900_000.4))
    assert answer.status_code == 204
    [event] = (await db.execute(select(Event))).scalars()
    assert (event.name, event.session_id) == ("screen_shown", None)
    assert event.device_id == "a" * 32
    assert (event.properties or {})["shown_ms"] == "900000"
    for table in (Visit, PageView):
        assert await db.scalar(select(func.count()).select_from(table)) == 0


def test_the_guide_knows_screens() -> None:
    guide = (REPO / "docs" / "web-analytics.md").read_text()
    by_hand = guide.split("do the same by hand:", 1)[1].split("```", 2)[1]
    found = {
        "the withdrawal by hand removes lx_screen": "lx_screen" in by_hand,
        "the table of events has `shown`": "| `shown`" in guide,
        "the tag without the module": "data-lx-screen" in guide,
    }
    assert all(found.values())


# ── a hostile sender, and the other pages ──


async def test_odd_screen_posts_break_no_page(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    client = dashboard_client
    odd: list[Any] = [-1, 1e300, "900000", None, True, [], {"a": 1}, 3_600_001, 0]
    for value in odd:
        answer = await _post(client, _event("shown", "/odd", shown_ms=value))
        assert answer.status_code == 204, (value, answer.text)
    answers = {
        "long": await _post(client, _event("shown", "/" + "x" * 1999, shown_ms=5)),
        "too long": await _post(client, _event("shown", "/" + "x" * 2000, shown_ms=5)),
        "proto": await _post(client, _event("shown", "/__proto__", shown_ms=5)),
        "mixed": await _post(
            client,
            _event("view", "/seen"),
            _event("shown", "/wall", shown_ms=5, label="x", visible_ms=9),
        ),
        "no device": await _post(
            client, _event("shown", "/wall", shown_ms=5), visitor_id=""
        ),
    }
    assert {name: answer.status_code for name, answer in answers.items()} == {
        "long": 204,
        "too long": 422,
        "proto": 204,
        "mixed": 204,
        "no device": 422,
    }
    statuses = {}
    pages = (
        "web",
        "web/content",
        "events",
        "events/content",
        "journey",
        "journey/content",
        "explorer/content",
        "devices/content",
        "overview/content",
        "overview/timeline",
        "overview/event-types",
        "overview/top-screens",
        "features/content",
        "errors/content",
    )
    for page in pages:
        for scope in ("", SITE):
            for hours in (0, 24):
                url = f"/dashboard/{page}?app_id={scope}&hours={hours}"
                statuses[url] = (await client.get(url)).status_code
    assert set(statuses.values()) == {200}
    summary = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 1))
    assert (summary.views, summary.visits, summary.visitors) == (1, 1, 1)


async def test_half_a_character_in_a_path_is_refused_as_for_a_view(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    codes = {}
    for kind in ("view", "shown"):
        body = json.dumps(
            {
                "visitor_id": "a" * 32,
                "session_id": "b" * 32,
                "events": [_event(kind, "/caf\ud83d")],
            }
        )
        answer = await client.post(
            f"/api/v2/web/{PROJECT}/events",
            content=body,
            headers={"User-Agent": CHROME, "Origin": "https://www.example.com"},
        )
        codes[kind] = answer.status_code
    assert codes["view"] == codes["shown"]


async def test_a_screens_id_can_be_erased(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(client, _event("shown", "/wall", shown_ms=5))
    await ErasureCoreService(db).erase("a" * 32, None)
    for table in (Event, Device):
        assert await db.scalar(select(func.count()).select_from(table)) == 0


@pytest.mark.parametrize("kiosks", [0, 10])
async def test_the_card_is_quick_for_a_month_of_ten_kiosks(
    db: AsyncSession, site: App, kiosks: int
) -> None:
    """Ten pages each, every hour, 30 days: 72,000 events."""
    await db.execute(
        text("""
        INSERT INTO events (id, app_id, name, timestamp, received_at, device_id, device_type,
                            platform, properties)
        SELECT gen_random_uuid(), 'www', 'screen_shown', at, at, md5(kiosk::text), 'Desktop', 'web',
               jsonb_build_object('screen', '/wall/' || page, 'view_id', md5(random()::text),
                 'browser', 'Chrome', 'os', 'Linux', 'country', 'Germany', 'city', 'Berlin',
                 'host', 'www.example.com', 'shown_ms', '360000')
        FROM generate_series(1, :kiosks) kiosk, generate_series(1, 10) page,
             generate_series(now() - interval '30 days', now(), interval '1 hour') at"""),
        {"kiosks": kiosks},
    )
    await db.execute(text("ANALYZE events"))
    service = WebAnalyticsCoreService(db)
    async with asyncio.timeout(BOUND):
        began = time.perf_counter()
        shown = await service.screens_shown(last_hours(SITE, 0))
        took = time.perf_counter() - began
    assert (shown is None) is (kiosks == 0)
    assert took < 4
