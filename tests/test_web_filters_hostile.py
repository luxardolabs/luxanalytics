"""A website's filtered pages under hostile and odd data."""

import html
import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import visit_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.schemas.web_analytics_schema import WebSelection
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.test_web_page_cost import _queries
from tests.website_rows import counts, derive, heavy_turn, last_hours

pytestmark = pytest.mark.db
SITE = "www"
NOW = datetime.now(UTC)
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


HEAVY = {
    "test_large_actions_do_not_slow_the_page",
    "test_filters_that_go_together_stay_quick",
    "test_one_visit_of_large_actions_opens_quickly",
}


@pytest.fixture(autouse=True)
def in_turn(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.function.__name__ in HEAVY:
        with heavy_turn():
            yield
    else:
        yield


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id="website_public_id_123456789",
        project_id="7000000000000001",
        app_id=SITE,
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


async def _view(
    db: AsyncSession, path: str, visit: str, at: datetime, **properties: str
) -> None:
    event_id = uuid4()
    await db.execute(
        insert(Event).values(
            id=event_id,
            app_id=SITE,
            name="screen_viewed",
            timestamp=at,
            received_at=at,
            session_id=visit,
            device_id=f"visitor-of-{visit}",
            platform="web",
            properties={"screen": path, "view_id": uuid4().hex, **properties},
        )
    )
    await visit_crud.merge(db, SITE, [event_id])


async def _post(
    client: AsyncClient, visit: str, kind: str, kept: bool = True, **fields: Any
) -> None:
    answer = await client.post(
        "/api/v2/web/7000000000000001/events",
        json={
            "visitor_id": visit,
            "visitor_kept": kept,
            "session_id": visit,
            "events": [
                {
                    "id": uuid4().hex,
                    "type": kind,
                    "view_id": uuid4().hex,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "path": "/",
                    **fields,
                }
            ],
        },
        headers={"User-Agent": CHROME, "Origin": "https://www.example.com"},
    )
    assert answer.status_code == 204, answer.text


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


async def _seed(
    db: AsyncSession, rows: int, name: str, who: str, visit: str, properties: str
) -> None:
    await db.execute(
        text(f"""
        INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
                            device_type, platform, properties)
        SELECT gen_random_uuid(), 'www', '{name}', now() - n * interval '10 ms',
               now() - n * interval '10 ms', {visit}, {who}, 'Desktop', 'web', {properties}
        FROM generate_series(1, {rows}) n""")
    )


async def _seconds(db: AsyncSession, **filters: str) -> dict[str, float]:
    """Each query of the page, stopped after 15 seconds."""
    found = {}
    await db.execute(text("SET LOCAL statement_timeout = '15s'"))
    for name, run in _queries(db, **filters).items():
        began = time.monotonic()
        try:
            async with db.begin_nested():
                await run()
        except DBAPIError:
            pass
        found[name] = round(time.monotonic() - began, 2)
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    return found


# ── cost ──


@pytest.mark.parametrize(
    ("kilobytes", "filtered"),
    [(0, False), (0, True), (60, False), (60, True)],
)
async def test_large_actions_do_not_slow_the_page(
    db: AsyncSession, kilobytes: int, filtered: bool
) -> None:
    """1,000 views and 5,000 actions: one address's minute. 0 KB is the control."""
    await _seed(
        db,
        1000,
        "screen_viewed",
        "'d' || n",
        "'s' || n",
        "jsonb_build_object('screen', '/', 'view_id', 'v' || n)",
    )
    noise = (
        "(SELECT string_agg(md5(random()::text || n || k), '')"
        " FROM generate_series(1, 480) k)"
    )
    filler = "".join(f", 'x{k}', {noise}" for k in range(kilobytes // 15))
    await _seed(
        db,
        5000,
        "action_performed",
        "'d' || (n % 1000 + 1)",
        "'s' || (n % 1000 + 1)",
        f"jsonb_build_object('screen', '/', 'label', 'Signed up'{filler})",
    )
    await derive(db)
    filters = {"action": "Action: Signed up"} if filtered else {}
    found = await _seconds(db, **filters)
    assert sum(found.values()) < 3, found


@pytest.mark.parametrize(
    "filters",
    [
        {"country": "XX"},
        {
            "country": "XX",
            "city": "C, R, XX",
            "browser": "B",
            "os": "O",
            "referrer": "evil.example",
            "campaign": "a / b / c",
        },
    ],
    ids=["one", "columns"],
)
@pytest.mark.parametrize("fresh", [True, False], ids=["analyzed", "stale"])
async def test_filters_that_go_together_stay_quick(
    db: AsyncSession, filters: dict[str, str], fresh: bool
) -> None:
    """40,000 ordinary visits, and 12,000 of one sender alike in every value."""
    await _seed(
        db,
        40_000,
        "screen_viewed",
        "'d' || (n / 2)",
        "'s' || n",
        "jsonb_build_object('screen', '/p' || (n % 400), 'view_id', 'v' || n, 'status', '200',"
        " 'country', 'C' || (n % 9), 'city', 'T' || (n % 90), 'browser', 'B' || (n % 5),"
        " 'os', 'O' || (n % 5), 'referrer_host', 'h' || (n % 90))",
    )
    if not fresh:
        await derive(db)
    same = (
        "'screen', '/evil', 'status', '404', 'country', 'XX', 'city', 'C', 'region', 'R',"
        " 'browser', 'B', 'os', 'O', 'referrer_host', 'evil.example', 'utm_source', 'a',"
        " 'utm_medium', 'b', 'utm_campaign', 'c', 'label', 'evil'"
    )
    for name in ("screen_viewed", "action_performed"):
        await _seed(
            db,
            12_000,
            name,
            "'e' || (n / 2)",
            "'x' || n",
            f"jsonb_build_object({same}, 'view_id', 'w' || n)",
        )
    if fresh:
        await derive(db)
    else:
        await visit_crud.rebuild(db, SITE)
    found = await _seconds(db, **filters)
    assert sum(found.values()) < 5, found


# ── figures ──


@pytest.mark.parametrize("first_day", ["2015-01-01", "2000-01-01"])
async def test_the_chart_of_every_day_the_field_offers_holds_every_view(
    db: AsyncSession, site: App, first_day: str
) -> None:
    await _view(db, "/", "v1", NOW - timedelta(hours=2))
    chosen = WebSelection(SITE, datetime.fromisoformat(first_day + "T00:00Z"), NOW)
    web = WebAnalyticsCoreService(db)
    assert (await web.summary(chosen)).views == 1
    assert sum(p.views for p in await web.timeline(chosen)) == 1


@pytest.mark.parametrize("days_later", [5, 12])
async def test_the_chart_holds_a_visit_that_went_on(
    db: AsyncSession, site: App, days_later: int
) -> None:
    began = NOW.replace(hour=12) - timedelta(days=20)
    await _view(db, "/", "v1", began)
    await _view(db, "/next", "v1", began + timedelta(days=days_later))
    day = began.replace(hour=0, minute=0, second=0, microsecond=0)
    chosen = WebSelection(SITE, day, day + timedelta(days=1), {"saw": "/next"})
    web = WebAnalyticsCoreService(db)
    assert (await web.summary(chosen)).views == 2
    assert sum(p.views for p in await web.timeline(chosen)) == 2


@pytest.mark.parametrize("kept", [True, False])
async def test_what_visitors_did_agrees_with_the_visits_that_acted(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, kept: bool
) -> None:
    visit = "a" * 32
    await _post(dashboard_client, visit, "view")
    await _post(dashboard_client, visit, "action", kept=kept, label="Signed up")
    web = WebAnalyticsCoreService(db)
    did = (await web.visits_by(last_hours(SITE, 24)))["action"]
    summary = await web.summary(last_hours(SITE, 24))
    assert sum(visits for _, visits in counts(did)) == summary.acted
    assert all(row.acted == row.visits for row in did)


@pytest.mark.parametrize("sent", [1, 2])
async def test_a_view_sent_twice_is_no_step_left_out(
    dashboard_client: AsyncClient, site: App, sent: int
) -> None:
    visit = "b" * 32
    for _ in range(sent):
        await _post(dashboard_client, visit, "view", view_id="c" * 32)
    page = await dashboard_client.get(f"/dashboard/web/visit/{visit}?app_id={SITE}")
    assert "Step by step" in page.text
    assert "steps are shown" not in _text(page.text)


@pytest.mark.parametrize("pages", [150, 203])
async def test_the_first_steps_are_the_first(
    db: AsyncSession, site: App, pages: int
) -> None:
    """`pages` pages, then one action: the steps shown skip none in between."""
    began = NOW - timedelta(hours=2)
    for number in range(pages):
        await _view(db, f"/{number}", "v1", began + timedelta(seconds=number))
    await db.execute(
        insert(Event).values(
            id=uuid4(),
            app_id=SITE,
            name="action_performed",
            timestamp=began + timedelta(seconds=pages),
            received_at=began + timedelta(seconds=pages),
            session_id="v1",
            device_id="visitor-of-v1",
            platform="web",
            properties={"screen": "/", "label": "end"},
        )
    )
    found = await WebAnalyticsCoreService(db).visit(SITE, "v1")
    assert found is not None
    texts = [step.text for step in found[1]]
    if "Action: end" in texts:
        assert f"/{pages - 1}" in texts


@pytest.mark.parametrize("app_id", [SITE, ""])
async def test_a_filter_the_page_names_is_applied(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, app_id: str
) -> None:
    await _view(db, "/", "v1", NOW - timedelta(hours=2), country="US")
    page = await dashboard_client.get(f"/dashboard/web?app_id={app_id}&country=DE")
    said = _text(page.text)
    if "Country: DE" in said:
        assert "No Visits" in said or "Website 0 0" in said


@pytest.mark.parametrize(
    "query",
    [
        "from=1772409600",
        "from=inf",
        "from=nan",
        "from=99999999999999999999999",
        "from=-1",
        "from=2100-01-01",
        "to=2000-01-01",
        "from=2000-01-01&to=2000-01-01",
        "hours=87600",
        "saw=%ED%A0%80",
        "saw=%0d%0a",
        "country=a&country=b",
        "page=1000000",
        "from=&to=&hours=0&city=x",
    ],
)
async def test_control_odd_addresses_are_answered(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, query: str
) -> None:
    await _view(db, "/", "v1", NOW - timedelta(hours=2))
    for path in ("web", "journey", "web/visits", "web/content"):
        for app_id in (SITE, ""):
            page = await dashboard_client.get(
                f"/dashboard/{path}?app_id={app_id}&{query}"
            )
            assert page.status_code in (200, 422), (path, query)


async def test_one_visit_of_large_actions_opens_quickly(
    db: AsyncSession, site: App
) -> None:
    noise = (
        "(SELECT string_agg(md5(random()::text || n || k), '')"
        " FROM generate_series(1, 480) k)"
    )
    filler = "".join(f", 'x{k}', {noise}" for k in range(4))
    await _seed(
        db, 1, "screen_viewed", "'d'", "'one'", "jsonb_build_object('screen', '/')"
    )
    await _seed(
        db,
        5000,
        "action_performed",
        "'d'",
        "'one'",
        f"jsonb_build_object('screen', '/', 'label', 'x' || n{filler})",
    )
    await derive(db)
    began = time.monotonic()
    assert await WebAnalyticsCoreService(db).visit(SITE, "one") is not None
    took = time.monotonic() - began
    assert took < 3


@pytest.mark.parametrize("year", [NOW.year, 2004])
async def test_a_visit_opens_at_the_time_its_list_says(
    dashboard_client: AsyncClient, site: App, year: int
) -> None:
    """A computer whose clock is wrong: the server's time is the visit's."""
    visit = "d" * 32
    before = datetime.now(UTC)
    sent = before.isoformat()
    await _post(
        dashboard_client, visit, "view", timestamp=sent.replace(sent[:4], str(year), 1)
    )
    listed = await dashboard_client.get(f"/dashboard/web/visits?app_id={SITE}")
    # The server's day, on either side of midnight.
    days = {before, datetime.now(UTC)}
    assert any(f"{day:%b %d}, " in _text(listed.text) for day in days)
    panel = await dashboard_client.get(f"/dashboard/web/visit/{visit}?app_id={SITE}")
    assert any(f"{day:%b %d %Y}" in _text(panel.text) for day in days)


async def test_control_the_same_ids_on_two_apps_stay_apart(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    other = App(
        id=uuid4(),
        public_id="other_public_id_123456789012",
        project_id="7000000000000002",
        app_id="other",
        name="Other",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(other)
    await db.flush()
    await _view(db, "/ours", "same", NOW - timedelta(hours=2))
    for name, label in (("screen_viewed", ""), ("action_performed", "theirs")):
        event_id = uuid4()
        await db.execute(
            insert(Event).values(
                id=event_id,
                app_id="other",
                name=name,
                timestamp=NOW - timedelta(hours=1),
                received_at=NOW - timedelta(hours=1),
                session_id="same",
                device_id="visitor-of-same",
                platform="web",
                properties={"screen": "/theirs", "label": label, "status": "404"},
            )
        )
        await visit_crud.merge(db, "other", [event_id])
    for query in ("", "&country=", "&saw=/ours"):
        for path in ("web", "web/visits", "journey", "web/visit/same"):
            page = await dashboard_client.get(f"/dashboard/{path}?app_id={SITE}{query}")
            assert page.status_code == 200
            assert "theirs" not in page.text, path
    web = WebAnalyticsCoreService(db)
    for name, value in (
        ("saw", "/theirs"),
        ("missing", "/theirs"),
        ("action", "Action: theirs"),
    ):
        assert (await web.summary(last_hours(SITE, 24, **{name: value}))).visits == 0


async def test_control_every_link_is_the_dashboards_and_reaches_its_visits(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    odd = "/a'b\"c&d=<img src=x onerror=alert(1)>;%27\u202e+ \U0001f600"
    await _view(
        db,
        odd,
        "v1",
        NOW - timedelta(days=3),
        utm_source="x'y&z",
        referrer_host="javascript:alert(1)//'",
        city="</a>'",
        country="D'E",
    )
    page = await dashboard_client.get(
        "/dashboard/web", params={"app_id": SITE, "hours": 720, "saw": odd}
    )
    assert "<img src=x" not in page.text
    [raw] = re.findall(r"data-point-urls='([^']*)'", page.text)
    points = [url for url in json.loads(html.unescape(raw)) if url]
    assert points
    links = [
        html.unescape(link)
        for link in re.findall(r'href="([^"]*)"', page.text)
        if "app_id=" in link
    ]
    assert len(links) > 10
    assert all(link.startswith("/dashboard/") for link in [*points, *links])
    for link in links:
        found = await dashboard_client.get(link)
        assert found.status_code == 200, link
        assert "No Visits" not in found.text, link


async def test_control_a_filter_is_in_no_log(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    for value in ("/people/ann-secret", "ann-secret" + "a" * 1001):
        for path in ("web", "journey", "web/visits"):
            await dashboard_client.get(
                f"/dashboard/{path}", params={"app_id": SITE, "saw": value}
            )
    ours = [
        r
        for r in caplog.records
        if "ann-secret" in str(r.__dict__)
        and not r.name.startswith(("httpx", "sqlalchemy", "asyncio"))
    ]
    assert not ours, [(r.name, r.getMessage()[:200]) for r in ours]
