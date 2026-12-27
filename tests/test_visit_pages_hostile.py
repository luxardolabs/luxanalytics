"""A website's pages under hostile data: long paths, the period before, single visits, every website."""

import html
import json
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import DID_KEPT, visit_crud
from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.visit_model import Visit
from app.schemas.web_analytics_schema import WebSelection
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.test_visit_did_hostile import WIDE, _say, _seed, _timed
from tests.test_web_filters_hostile import _post, _text
from tests.test_web_page_cost import _queries, _temp
from tests.website_rows import derive, last_hours

pytestmark = pytest.mark.db
SITE = "www"
NOW = datetime.now(UTC)
EVIL = '"><script>alert(1)</script>'


def _app(app_id: str, number: int, name: str = "Website", **more: Any) -> App:
    return App(
        **{
            "id": uuid4(),
            "public_id": f"website_public_id_{number:09}",
            "project_id": f"{7_000_000_000_000_000 + number}",
            "app_id": app_id,
            "name": name,
            "kind": AppKind.WEB,
            "allowed_hosts": ["www.example.com"],
            **more,
        }
    )


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = _app(SITE, 1)
    db.add(app)
    await db.flush()
    return app


async def _event(
    db: AsyncSession,
    name: str,
    visit: str,
    at: datetime,
    app: str = SITE,
    visitor: str | None = None,
    merge: bool = True,
    **properties: str,
) -> UUID:
    event_id = uuid4()
    await db.execute(
        insert(Event).values(
            id=event_id,
            app_id=app,
            name=name,
            timestamp=at,
            received_at=at,
            session_id=visit,
            device_id=visitor or f"visitor-of-{visit}",
            platform="web",
            properties={"screen": "/", **properties},
        )
    )
    if merge:
        await visit_crud.merge(db, app, [event_id])
    return event_id


async def _as_planned(_db: AsyncSession) -> None:
    """In place of never_row_by_row: the planner chooses, as before the change."""


# ── 1. an unchanged list is not written again ──


@pytest.mark.parametrize("said", ["a kept name", "a name past the kept"])
async def test_an_unchanged_did_is_not_written_again(
    db: AsyncSession, site: App, said: str
) -> None:
    """A visit holds DID_KEPT wide names; 200 more posts each say one thing that changes none."""
    rng = random.Random(1)
    labels = [f"{n:02}" + "".join(rng.choices(WIDE, k=198)) for n in range(DID_KEPT)]
    ids = [await _event(db, "screen_viewed", "v1", NOW, merge=False)]
    ids += [
        await _event(db, "action_performed", "v1", NOW, merge=False, label=label)
        for label in labels
    ]
    await visit_crud.merge(db, SITE, ids)
    label = labels[0] if said == "a kept name" else "zz"
    again = [
        await _event(db, "action_performed", "v1", NOW, merge=False, label=label)
        for _ in range(200)
    ]
    read = select(Visit.did).where(Visit.session_id == "v1")
    was = (await db.execute(read)).scalar_one()
    size = text("SELECT pg_total_relation_size('visits')")
    before = await db.scalar(size)
    for event_id in again:
        await visit_crud.merge(db, SITE, [event_id])
    grown = ((await db.scalar(size)) - before) / 200
    assert (await db.execute(read)).scalar_one() == was
    _say(f"DID {said}: {grown:.0f} B/post")
    assert grown < 4096, grown


# ── 2. one page view told twice, as kept and as not ──


@pytest.mark.parametrize("again", [True, False], ids=["control", "not kept"])
async def test_the_chart_adds_up_to_the_page_views(
    client: AsyncClient, db: AsyncSession, site: App, again: bool
) -> None:
    for kept in (True, again, again):
        await _post(client, "visitor-1", "view", kept, view_id="view-one", path="/a")
    chosen = last_hours(SITE, 24, saw="/a")
    web = WebAnalyticsCoreService(db)
    views = (await web.summary(chosen)).views
    drawn = sum(p.views for p in await web.timeline(chosen))
    [visit], _ = await web.visits(chosen, skip=0, limit=10)
    assert (drawn, visit.page_views) == (views, views)


# ── 4. what the change says ──


async def test_a_figure_that_changed_is_not_said_to_be_unchanged(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _event(db, "screen_viewed", "old", NOW - timedelta(hours=60))
    for hours, count in ((30, 400), (3, 401)):
        at = NOW - timedelta(hours=hours)
        ids = [
            await _event(db, "screen_viewed", f"{hours}-{n}", at, merge=False)
            for n in range(count)
        ]
        await visit_crud.merge(db, SITE, ids)
    page = _text((await dashboard_client.get(f"/dashboard/web?app_id={SITE}")).text)
    assert "Visits 401" in page
    assert "Visits 401 no change , was 400" not in page


# ── 5. each point of the chart ──


@pytest.mark.parametrize("quiet", [False, True], ids=["control", "a quiet day"])
async def test_every_point_leads_to_a_page_that_is_not_empty(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, quiet: bool
) -> None:
    late = NOW.replace(hour=0, minute=0) - timedelta(hours=1)
    for days in range(10):
        if not (quiet and days == 4):
            await _event(db, "screen_viewed", f"v{days}", late - timedelta(days=days))
    page = await dashboard_client.get(f"/dashboard/web?app_id={SITE}&hours=720")
    [raw] = re.findall(r"data-point-urls='([^']*)'", page.text)
    leading = [url for url in json.loads(html.unescape(raw)) if url]
    assert len(leading) == (9 if quiet else 10)
    empty = [
        url for url in leading if "No Visits" in (await dashboard_client.get(url)).text
    ]
    assert not empty


# ── 6. half an hour of one sender at the beacon whose pages are all different ──


@pytest.mark.parametrize("wide", [False, True], ids=["control", "wide"])
async def test_different_missing_pages_leave_the_page_quick(
    db: AsyncSession, site: App, wide: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    noise = (
        "'/' || (SELECT string_agg(chr(131072 + (random() * 40000)::int), '')"
        " FROM generate_series(1, 499) k WHERE n > 0)"
        if wide
        else "'/' || md5(random()::text)"
    )
    said = (
        f"jsonb_build_object('screen', {noise}, 'status', '404', 'view_id', 'v' || n)"
    )
    await _seed(db, SITE, 60_000, "screen_viewed", "'s' || (n % 3000)", said)
    await derive(db)
    found: dict[str, dict[str, float]] = {}
    for planner in ("as it is", "as planned"):
        if planner == "as planned":
            monkeypatch.setattr("app.crud.web_crud.never_row_by_row", _as_planned)
        async with db.begin_nested() as kept:
            found[planner] = {
                name: await _timed(db, run, 60) for name, run in _queries(db).items()
            }
            await kept.rollback()
        for name in ("pages", "missing", "transitions"):
            run = _queries(db)[name]
            async with db.begin_nested() as kept:
                await db.execute(text("SET LOCAL statement_timeout = '60s'"))
                try:
                    written = await _temp(db, run)
                except DBAPIError:
                    written = -1
                await kept.rollback()
            _say(f"PAGES wide={wide} {planner} {name}: {written / 1e6:.0f} MB temp")
    _say(f"PAGES wide={wide}: {found}")
    assert max(found["as it is"].values()) < 3, found


# ── controls: what held ──


@pytest.mark.parametrize("purged", [None, 6, 12])
@pytest.mark.parametrize("seed", range(4))
async def test_control_the_period_before_is_what_the_events_say(
    db: AsyncSession, site: App, seed: int, purged: int | None
) -> None:
    rng = random.Random(seed)
    sent: list[tuple[datetime, str, str]] = []
    for _ in range(250):
        at = NOW - timedelta(hours=rng.random() * 24 * 20)
        visit = f"v{rng.randrange(120)}"
        country = "AB"[int(visit[1:]) % 2]
        await _event(db, "screen_viewed", visit, at, country=country)
        sent.append((at, visit, country))
    if purged:
        site.retention_days = purged
        await db.flush()
        retention = RetentionCoreService(db)
        for item in await retention.due_days(NOW):
            await retention.purge_day(item.app_id, item.day, NOW)
        await derive(db)
        kept = set(await db.scalars(select(Event.received_at)))
        sent = [row for row in sent if row[0] in kept]
        assert 0 < len(sent) < 250
    began: dict[str, datetime] = {}
    for at, visit, _ in sent:
        began[visit] = min(at, began.get(visit, at))
    oldest = min(at for at, _, _ in sent)
    web = WebAnalyticsCoreService(db)
    compared = 0
    for hours in (6, 24, 60, 72, 140, 168, 230, 300):
        for ago in (0, 30):
            for filters in ({}, {"country": "A"}):
                end = NOW - timedelta(hours=ago)
                span = timedelta(hours=hours)
                chosen = WebSelection(SITE, end - span, end, filters)
                found = await web.summary_before(chosen)
                since, until = end - 2 * span, end - span
                if oldest > since:
                    assert found is None, (hours, ago)
                    continue
                assert found is not None
                compared += 1
                visits = {
                    v
                    for _, v, c in sent
                    if since <= began[v] < until and (not filters or c == "A")
                }
                views = [
                    v
                    for at, v, _ in sent
                    if (v in visits if filters else since <= at < until)
                ]
                counted = (found.visits, found.views)
                assert counted == (len(visits), len(views)), (hours, ago, filters)
                if not filters:
                    listed = await web.websites_before([SITE], end - span, end)
                    assert listed[SITE].visits == len(visits)
    assert compared


@pytest.mark.parametrize(
    "visit",
    [
        *("a/b", "a/../b", "%2e%2e", "content", "?x=1#y", "v\n", " v", "<b>'\""),
        *("é\u202e", "x" * 255),
    ],
)
async def test_control_the_slider_opens_its_own_visit_only(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, visit: str
) -> None:
    db.add(_app("two", 2))
    await db.flush()
    for app, page in ((SITE, "/mine"), ("two", "/theirs")):
        await _event(db, "screen_viewed", visit, NOW, app=app, screen=page + EVIL)
        label = f"{page}-did{EVIL}"
        await _event(db, "action_performed", visit, NOW, app=app, label=label)
    listed = await dashboard_client.get(f"/dashboard/web/visits?app_id={SITE}")

    def links(page: str) -> set[str]:
        return {html.unescape(url) for url in re.findall(r'hx-get="([^"]*)"', page)}

    [link] = {url for url in links(listed.text) if "/web/visit/" in url}
    panel = (await dashboard_client.get(link)).text
    assert "/mine" in panel
    assert "Action: /mine-did" in panel
    assert "/theirs" not in panel + listed.text
    assert "<script>alert" not in panel + listed.text
    [events] = links(panel)
    answer = (await dashboard_client.get(events)).text
    assert "/mine" in answer
    assert "/theirs" not in answer
    own = f"/dashboard/web/visit/{quote(visit, safe='')}"
    for other in ("", "?app_id=", "?app_id=nobody"):
        assert "/mine" not in (await dashboard_client.get(own + other)).text


async def test_control_all_apps_counts_what_each_page_does(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    names = {"b&c=<i>": "<img src=x onerror=1>", "a/../é ?#": "Same", "p%20": "Same"}
    for n, (app_id, name) in enumerate(names.items()):
        db.add(_app(app_id, n + 10, name, is_active=n != 1))
    db.add(_app("mob", 20, "Mobile-one", kind=AppKind.MOBILE, allowed_hosts=[]))
    await db.flush()
    rng = random.Random(5)
    for app_id in (SITE, *names):
        await _event(db, "screen_viewed", "old", NOW - timedelta(days=30), app=app_id)
        for _ in range(40):
            await _event(
                db,
                rng.choice(["screen_viewed", "link_clicked"]),
                f"v{rng.randrange(20)}",
                NOW - timedelta(hours=rng.random() * 48),
                app=app_id,
                visitor=f"d{rng.randrange(9)}",
            )
    page = await dashboard_client.get("/dashboard/web?app_id=&hours=24&country=X")
    assert "<img src=x" not in page.text
    body = page.text.split("All websites")[1]
    assert "Mobile-one" not in body
    rows = re.findall(r'<tr class="hover.*?</tr>', body, re.DOTALL)
    assert len(rows) == 4
    for row in rows:
        [url] = re.findall(r'<a href="([^"]*)"', row)
        own = _text((await dashboard_client.get(html.unescape(url))).text)
        cells = [_text(c) for c in re.findall(r"<td.*?</td>", row, re.DOTALL)]
        change = "" if cells[3] == "—" else cells[3]
        assert f"Visits {cells[2]} {change}" in own, cells
        assert f"Bounce rate {cells[4]} " in own, cells


@pytest.mark.parametrize(
    "query",
    [
        *("from=inf", "from=nan", "from=1e400", "from=" + "9" * 22, "from=-1"),
        *("from=0", "from=946684800", "from=2100-01-01", "to=2000-01-01"),
        *("from=2000-01-01&to=2000-01-01", "from=2099-12-31&to=2000-01-01"),
        *("from=2026-02-30", "from=2026-12-27T00:00:00", "hours=", "hours=1.0"),
        *("hours=-1", "hours=87600", "hours=87601", "hours=" + "9" * 22),
        *("country=%ED%A0%80", "country=%00", "saw=%FF", "action=%7Ba,b%7D"),
        *("campaign=%27%22%3C", "page=0", "from=&to=&country=", "country=a&country=b"),
        "saw=" + "x" * 1001,
    ],
)
async def test_control_no_address_is_an_error(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, query: str
) -> None:
    await _event(db, "screen_viewed", "v1", NOW)
    for path in ("web", "journey", "web/visits"):
        for part in (path, f"{path}/content"):
            for app_id in (SITE, ""):
                page = await dashboard_client.get(
                    f"/dashboard/{part}?app_id={app_id}&{query}"
                )
                assert page.status_code in (200, 422), (part, app_id)


async def test_control_the_settings_end_with_the_transaction(
    real_commits: None,
) -> None:
    from app.db.database import AsyncSessionLocal, async_engine

    read = text(
        "SELECT current_setting('enable_nestloop'), current_setting('jit'), pg_backend_pid()"
    )
    seen = []
    for finish in ("commit", "rollback", "close", "error"):
        async with AsyncSessionLocal() as db:
            seen.append(tuple((await db.execute(read)).one()))
            await web_crud.first_view_at(db, SITE)
            assert (await db.execute(read)).one()[0] == "off"
            if finish == "error":
                with pytest.raises(DBAPIError):
                    await db.execute(text("SELECT 1/0"))
            elif finish != "close":
                await getattr(db, finish)()
    async with AsyncSessionLocal() as db:
        seen.append(tuple((await db.execute(read)).one()))
    await async_engine.dispose()
    assert len(set(seen)) == 1, seen
    assert seen[0][0] == "on"


@pytest.mark.parametrize("wide", [False, True], ids=["names", "wide names"])
async def test_control_a_rebuild_of_two_long_visits(
    db: AsyncSession, wide: bool
) -> None:
    noise = (
        "(SELECT string_agg(chr(131072 + (random() * 40000)::int), '')"
        " FROM generate_series(1, 200) k WHERE n > 0)"
        if wide
        else "'name ' || n"
    )
    said = f"jsonb_build_object('screen', '/', 'label', {noise})"
    await _seed(db, SITE, 60_000, "action_performed", "'s' || (n % 2)", said)
    await db.execute(text("ANALYZE events"))
    took = await _timed(db, lambda: visit_crud.rebuild(db, SITE), 90)
    _say(f"LONG wide={wide}: {took}s")
    assert took < 20


@pytest.mark.parametrize("hours", [1, 6, 24, 168, 720, 8760, 8761, 0])
async def test_control_the_mobile_timeline_is_what_the_events_say(
    db: AsyncSession, hours: int
) -> None:
    rng = random.Random(hours)
    now = datetime.now(UTC)
    ats = [
        now - timedelta(hours=rng.choice([1, 20, 700, 9000]) * rng.random())
        for _ in range(60)
    ]
    for at in ats:
        for app in ("mob", "other"):
            await _event(db, "app_launched", "m1", at, app=app, merge=False)
    found = await AnalyticsCoreService(db).get_timeline_data("mob", hours)
    inside = [at for at in ats if not hours or at >= now - timedelta(hours=hours)]
    assert sum(p["count"] for p in found) == len(inside)


async def test_control_a_mobile_journey_knows_no_filter_and_no_website(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    db.add(_app("mob", 20, "Mobile", kind=AppKind.MOBILE, allowed_hosts=[]))
    await db.flush()
    for app in ("mob", SITE):
        for n, name in enumerate(
            ["screen_viewed"] * 3 + ["button_tap", "app_launched"]
        ):
            at = NOW - timedelta(minutes=9 - n)
            said = {"screen": f"{app}-{n}", "button": "go", "launch_type": "cold"}
            await _event(db, name, "same", at, app=app, merge=app == SITE, **said)

    async def journey(app: str, query: str) -> str:
        url = f"/dashboard/journey/content?app_id={app}{query}"
        return (await dashboard_client.get(url)).text

    plain = await journey("mob", "&hours=24")
    assert "mob-2" in plain
    assert f"{SITE}-" not in plain
    assert plain == await journey(
        "mob", "&hours=24&country=XX&saw=/x&from=2020-01-01&to=2020-01-02"
    )
    website = await journey(SITE, "&hours=24")
    assert "www-2" in website
    assert "mob-" not in website
    assert "www-2" not in await journey(SITE, "&from=2020-01-01&to=2020-01-02")
    assert "www-2" not in await journey(SITE, "&country=XX")


async def test_control_one_visit_of_many_actions_opens_quickly(
    db: AsyncSession, site: App
) -> None:
    said = "jsonb_build_object('screen', '/', 'label', 'x')"
    view = "jsonb_build_object('screen', '/')"
    await _seed(db, SITE, 60_000, "screen_viewed", "'s' || n", view)
    await _seed(db, SITE, 60_000, "action_performed", "'s0'", said)
    await _seed(db, SITE, 1, "screen_viewed", "'s0'", view)
    await derive(db)
    opened: Callable[[], Awaitable[Any]] = lambda: WebAnalyticsCoreService(db).visit(
        SITE, "s0"
    )
    began = time.monotonic()
    assert await opened() is not None
    assert time.monotonic() - began < 2


async def test_long_paths_are_read_once(db: AsyncSession, site: App) -> None:
    """30,000 events of different paths of 2 KB, which the table keeps apart from their rows."""
    noise = (
        "'/' || (SELECT string_agg(chr(131072 + (random() * 40000)::int), '')"
        " FROM generate_series(1, 499) k WHERE n > 0)"
    )
    said = (
        f"jsonb_build_object('screen', {noise}, 'load_ms', '5', 'visible_ms', '5',"
        " 'view_id', 'v' || n)"
    )
    for name in ("screen_viewed", "page_left"):
        await _seed(db, SITE, 15_000, name, "'s' || (n % 3000)", said)
    await derive(db)
    took = {name: await _timed(db, run, 60) for name, run in _queries(db).items()}
    assert max(took.values()) < 2, took
