"""A website's filtered pages under hostile data: `visits.did`, the breakdowns and the chart's buckets."""

import asyncio
import fcntl
import html
import json
import random
import re
import tempfile
import time
import warnings
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import (
    DID_KEPT,
    visit_crud,
)
from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.visit_model import Visit
from app.schemas.web_analytics_schema import WebSelection
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.event_core_service import WebsiteBusy
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.test_visit_rows import _app, _ingest, _rows, _sent
from tests.test_web_page_cost import _queries, _temp
from tests.website_rows import derive, heavy_turn, last_hours

pytestmark = pytest.mark.db
SITE = "www"
NOW = datetime.now(UTC)
# Four bytes each and nothing alike: a label as large as one gets.
WIDE = [chr(code) for code in range(0x20000, 0x2A000)]


HEAVY = {
    "test_a_rebuild_is_quick_whatever_the_statistics_say",
    "test_the_action_filter_with_others_is_quick",
    "test_the_breakdowns_write_no_large_temporary_files",
    "test_a_post_reads_no_other_visit",
    "test_a_website_the_statistics_never_saw_is_quick_to_read_and_to_erase",
    "test_a_full_post_of_actions_is_quick",
    "test_ten_minutes_of_one_sender_leave_the_lists_quick",
}


@pytest.fixture(autouse=True)
def in_turn(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.function.__name__ in HEAVY:
        with heavy_turn():
            yield
    else:
        yield


def _say(line: str) -> None:
    """In the run's summary, whatever the test's result."""
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn(line, stacklevel=2)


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


async def _seed(
    db: AsyncSession, app: str, rows: int, name: str, visit: str, properties: str
) -> None:
    await db.execute(
        text(f"""
        INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
                            device_type, platform, properties)
        SELECT gen_random_uuid(), '{app}', '{name}', now() - n * interval '10 ms',
               now() - n * interval '10 ms', {visit}, 'd' || {visit}, 'Desktop', 'web',
               {properties}
        FROM generate_series(1, {rows}) n""")
    )


async def _event(
    db: AsyncSession, name: str, visit: str, at: datetime, **properties: str
) -> UUID:
    event_id = uuid4()
    await db.execute(
        insert(Event).values(
            id=event_id,
            app_id=SITE,
            name=name,
            timestamp=at,
            received_at=at,
            session_id=visit,
            device_id=f"visitor-of-{visit}",
            platform="web",
            properties={"screen": "/", **properties},
        )
    )
    return event_id


async def _timed(db: AsyncSession, run: Any, seconds: int = 30) -> float:
    await db.execute(text(f"SET LOCAL statement_timeout = '{seconds}s'"))
    began = time.monotonic()
    try:
        async with db.begin_nested():
            await run()
    except DBAPIError as error:
        assert "timeout" in str(error.orig), error
    await db.execute(text("SET LOCAL statement_timeout = 0"))
    return round(time.monotonic() - began, 2)


VIEW = (
    "jsonb_build_object('screen', '/p' || (n % 400), 'view_id', 'v' || n, 'status', '200',"
    " 'country', 'C' || (n % 9), 'city', 'T' || (n % 90), 'browser', 'B' || (n % 5),"
    " 'os', 'O' || (n % 5), 'referrer_host', 'h' || (n % 90))"
)
DONE = "jsonb_build_object('screen', '/', 'label', 'Signed up ' || (n % 20))"


# ── 1. a rebuild, and a post, while the statistics of `visits` do not know the website ──


@pytest.mark.parametrize("statistics", ["fresh", "never", "other site only"])
async def test_a_rebuild_is_quick_whatever_the_statistics_say(
    db: AsyncSession, statistics: str
) -> None:
    """Two websites, rebuilt one after the other as app.scripts.rebuild_visits does."""
    for app in ("other", SITE):
        await _seed(db, app, 20_000, "screen_viewed", "'s' || n", VIEW)
        await _seed(db, app, 20_000, "action_performed", "'s' || n", DONE)
    await db.execute(text("ANALYZE events"))
    await visit_crud.rebuild(db, "other")
    if statistics == "other site only":
        await db.execute(text("ANALYZE visits"))
        await db.execute(text("ANALYZE page_views"))
    if statistics == "fresh":
        await visit_crud.rebuild(db, SITE)
        await db.execute(text("ANALYZE visits"))
        await db.execute(text("ANALYZE page_views"))
    took = await _timed(db, lambda: visit_crud.rebuild(db, SITE), 60)
    _say(f"REBUILD {statistics}: {took}s")
    posts = {}
    for name in ("screen_viewed", "action_performed"):
        ids = [await _event(db, name, f"s{n}", NOW, label="x") for n in range(20)]
        began = time.monotonic()
        for event_id in ids:
            await visit_crud.merge(db, SITE, [event_id])
        posts[name] = round((time.monotonic() - began) / 20 * 1000, 1)
    _say(f"POST ms {statistics}: {posts}")
    # A plan that compares every row with every other takes many minutes.
    assert took < 60
    assert max(posts.values()) < 100, posts


# ── 2. the action filter with others, one sender's visits alike ──


@pytest.mark.parametrize("fresh", [True, False], ids=["analyzed", "stale"])
@pytest.mark.parametrize(
    "filters",
    [
        {"action": "Action: evil"},
        {"action": "Action: evil", "country": "XX"},
        {"action": "Action: evil", "saw": "/evil", "missing": "/evil"},
        {"action": "Action: evil", "country": "XX", "city": "C, XX", "saw": "/evil"},
    ],
    ids=["action", "country", "pages", "all"],
)
async def test_the_action_filter_with_others_is_quick(
    db: AsyncSession, filters: dict[str, str], fresh: bool
) -> None:
    await _seed(db, SITE, 20_000, "screen_viewed", "'s' || n", VIEW)
    await _seed(db, SITE, 10_000, "action_performed", "'s' || n", DONE)
    if not fresh:
        await derive(db)
    evil = (
        "jsonb_build_object('screen', '/evil', 'status', '404', 'country', 'XX', 'city', 'C',"
        " 'label', 'evil', 'view_id', 'w' || n)"
    )
    for name in ("screen_viewed", "action_performed"):
        await _seed(db, SITE, 6_000, name, "'x' || n", evil)
    if fresh:
        await derive(db)
    else:
        await visit_crud.rebuild(db, SITE)
    found = {
        name: await _timed(db, run, 15) for name, run in _queries(db, **filters).items()
    }
    chosen = last_hours(SITE, 24, **filters)
    found["span"] = await _timed(db, lambda: web_crud.first_plotted_at(db, chosen), 15)
    _say(f"FILTER {list(filters)} {fresh} {found}")
    assert sum(found.values()) < 5, found


# ── 3. what each post writes ──


@pytest.mark.parametrize("wide", [False, True], ids=["control", "wide names"])
async def test_a_post_writes_about_what_it_brings(
    db: AsyncSession, site: App, wide: bool
) -> None:
    """One sender's visit has done DID_KEPT things; 200 more posts each repeat one of them."""
    rng = random.Random(1)
    labels = [
        "".join(rng.choices(WIDE, k=200)) if wide else f"name {n}"
        for n in range(DID_KEPT)
    ]
    ids = [await _event(db, "screen_viewed", "v1", NOW)]
    ids += [
        await _event(db, "action_performed", "v1", NOW, label=label) for label in labels
    ]
    await visit_crud.merge(db, SITE, ids)
    again = [
        await _event(db, "action_performed", "v1", NOW, label=labels[0])
        for _ in range(200)
    ]
    size = text("SELECT pg_total_relation_size('visits')")
    lsn = text("SELECT pg_current_wal_insert_lsn() - '0/0'::pg_lsn")
    before, wal = await db.scalar(size), await db.scalar(lsn)
    began = time.monotonic()
    for event_id in again:
        await visit_crud.merge(db, SITE, [event_id])
    took = time.monotonic() - began
    grown = ((await db.scalar(size)) - before) / 200
    logged = float((await db.scalar(lsn)) - wal) / 200
    _say(
        f"WRITE wide={wide}: {grown:.0f} B/post table, {logged:.0f} B/post WAL,"
        f" {took * 5:.1f} ms/post"
    )
    assert grown < 8192, grown


# ── 4. temporary files of the breakdowns ──


@pytest.mark.parametrize("kind", ["ordinary", "same visits, no names", "names inline"])
async def test_the_breakdowns_write_no_large_temporary_files(
    db: AsyncSession, kind: str
) -> None:
    """75,000 ordinary visits; or 40,000 with two names each that do not compress."""
    rows = 75_000 if kind == "ordinary" else 40_000
    await _seed(db, SITE, rows, "screen_viewed", "'s' || n", VIEW)
    if kind != "ordinary":
        noise = (
            "(SELECT string_agg(chr(131072 + (random() * 40000)::int), '')"
            " FROM generate_series(1, 200) k WHERE n > 0)"
        )
        await _seed(
            db,
            SITE,
            rows * 2,
            "action_performed",
            f"'s' || (n % {rows} + 1)",
            f"jsonb_build_object('screen', '/', 'label', {noise})",
        )
    await derive(db)
    if kind == "same visits, no names":
        await db.execute(text("UPDATE visits SET did = '{}'"))
    size = await db.scalar(text("SELECT pg_total_relation_size('visits')"))
    chosen = last_hours(SITE, 24)
    written = await _temp(db, lambda: web_crud.visits_by(db, chosen))
    took = await _timed(db, lambda: web_crud.visits_by(db, chosen))
    did = await _timed(db, lambda: web_crud.visits_by_action(db, chosen))
    _say(
        f"TEMP {kind}: {written / 1e6:.0f} MB temp, visits {size / 1e6:.0f} MB,"
        f" visits_by {took}s, by_action {did}s"
    )
    assert written < 32 * 1024 * 1024, written


# ── 5. the chart's buckets ──


@pytest.mark.parametrize("since", ["2020-01-01", None], ids=["2020", "control ever"])
async def test_the_chart_of_a_young_site_has_more_than_one_point(
    db: AsyncSession, site: App, since: str | None
) -> None:
    """A website three days old, asked for from long before it began, or for all time."""
    for days in range(4):
        event_id = await _event(
            db, "screen_viewed", f"v{days}", NOW - timedelta(days=days, hours=1)
        )
        await visit_crud.merge(db, SITE, [event_id])
    start = datetime.fromisoformat(since + "T00:00Z") if since else None
    points = await WebAnalyticsCoreService(db).timeline(WebSelection(SITE, start, NOW))
    assert sum(p.views for p in points) == 4
    assert len(points) > 2, points


@pytest.mark.parametrize("seed", range(6))
async def test_control_the_chart_adds_up_at_every_range(
    db: AsyncSession, site: App, seed: int
) -> None:
    rng = random.Random(seed)
    for number in range(40):
        at = NOW - timedelta(
            hours=rng.choice([1, 30, 200, 900, 9000, 60000]) * rng.random()
        )
        event_id = await _event(
            db, "screen_viewed", f"v{number % 12}", at, country=rng.choice("AB")
        )
        await visit_crud.merge(db, SITE, [event_id])
    web = WebAnalyticsCoreService(db)
    for hours in (1, 6, 24, 25, 168, 169, 720, 721, 8760, 8761, 87600, 0):
        for ago in (0, 5, 500):
            for filters in ({}, {"country": "A"}):
                end = NOW - timedelta(hours=ago)
                start = end - timedelta(hours=hours) if hours else None
                chosen = WebSelection(SITE, start, end, filters)
                points = await web.timeline(chosen)
                views = (await web.summary(chosen)).views
                assert sum(p.views for p in points) == views, (hours, ago, filters)


# ── 7. did, against what the events say ──


@pytest.mark.parametrize("seed", range(5))
async def test_control_did_is_what_the_events_say_in_any_batches(
    db: AsyncSession, site: App, seed: int
) -> None:
    rng = random.Random(seed)
    names = [f"{c}{n}" for n in range(40) for c in ("a", "A", "é", "É", " ", "-", "ß")]
    ids = [await _event(db, "screen_viewed", f"s{n}", NOW) for n in range(3)]
    for _ in range(300):
        extra = {"visitor_not_kept": "true"} if rng.random() < 0.1 else {}
        ids.append(
            await _event(
                db,
                rng.choice(["action_performed", "link_clicked"]),
                f"s{rng.randrange(3)}",
                NOW,
                label=rng.choice(names) + ("" if rng.random() < 0.9 else "\n\u200b"),
                **extra,
            )
        )
    rng.shuffle(ids)
    rest = ids
    while rest:
        size = rng.choice([1, 2, 30, 80])
        await visit_crud.merge(db, SITE, rest[:size])
        rest = rest[size:]
    read = select(Visit.session_id, Visit.did).order_by(Visit.session_id)
    merged = [(row[0], list(row[1])) for row in (await db.execute(read)).all()]
    db.expire_all()
    await visit_crud.rebuild(db, SITE)
    again = [(row[0], list(row[1])) for row in (await db.execute(read)).all()]
    assert merged == again
    assert [len(did) for _, did in merged] == [DID_KEPT] * 3
    assert json.dumps(merged)


# ── 8. where the chart's points lead ──


@pytest.mark.parametrize("minutes", [5, 25], ids=["control", "past midnight"])
async def test_a_point_of_a_filtered_chart_leads_to_its_page_views(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, minutes: int
) -> None:
    """A visit begun at 23:45 that looked at a second page `minutes` later."""
    began = (NOW - timedelta(days=3)).replace(hour=23, minute=45, second=0)
    for at, page in ((began, "/a"), (began + timedelta(minutes=minutes), "/b")):
        event_id = await _event(db, "screen_viewed", "v1", at, screen=page)
        await visit_crud.merge(db, SITE, [event_id])
    answer = await dashboard_client.get(
        "/dashboard/web", params={"app_id": SITE, "hours": 168, "saw": "/b"}
    )

    def attribute(name: str) -> Any:
        [raw] = re.findall(rf"data-{name}='([^']*)'", answer.text)
        return json.loads(html.unescape(raw))

    views = attribute("chart-config")["data"]["datasets"][0]["data"]
    urls = attribute("point-urls")
    assert sum(views) == 2
    for count, url in zip(views, urls, strict=True):
        if count:
            found = await dashboard_client.get(url)
            assert "No Visits" not in found.text, (count, url)


# ── 9. a page of the busiest kind ──


async def test_the_page_of_a_young_site_can_be_clicked_from_an_old_date(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for days in range(4):
        event_id = await _event(
            db, "screen_viewed", f"v{days}", NOW - timedelta(days=days, hours=1)
        )
        await visit_crud.merge(db, SITE, [event_id])
    for query in ("hours=0", "from=2020-01-01"):
        page = await dashboard_client.get(f"/dashboard/web?app_id={SITE}&{query}")
        _say(f"CLICK {query}: {'data-point-urls' in page.text}")
        assert "data-point-urls" in page.text, query


async def _did_cost(db: AsyncSession, name: str) -> tuple[float, int]:
    """(ms, blocks read) of the statement that writes `did`, for a post of one event."""
    event_id = await _event(db, name, "s5", NOW, label="x")
    await visit_crud.merge(db, SITE, [event_id])
    connection = await db.connection()
    sent: list[tuple[str, Any]] = []

    def keep(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> None:
        sent.append((sql, parameters))

    listened = connection.sync_connection
    event.listen(listened, "before_cursor_execute", keep)
    await visit_crud.merge(db, SITE, [event_id])
    event.remove(listened, "before_cursor_execute", keep)
    # The page views' statement, then the visits'.
    _, (sql, parameters) = sent
    answer = (
        await connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters
        )
    ).scalar_one()
    [found] = json.loads(answer) if isinstance(answer, str) else answer
    nodes: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        nodes.append(
            f"{node['Node Type']} {node.get('Index Name', node.get('Relation Name', ''))}"
            f" est {node['Plan Rows']} act {node['Actual Rows']}x{node['Actual Loops']}"
        )
        for below in node.get("Plans", []):
            walk(below)

    walk(found["Plan"])
    _say(f"PLAN {name}: {found['Execution Time']} ms: " + " | ".join(nodes))
    blocks = found["Plan"]["Shared Hit Blocks"] + found["Plan"]["Shared Read Blocks"]
    return found["Execution Time"], blocks


@pytest.mark.parametrize("known", [True, False], ids=["control", "unknown"])
async def test_a_post_reads_no_other_visit(db: AsyncSession, known: bool) -> None:
    """60,000 visits of a website that the last ANALYZE of `visits` did not see: one rebuilt or grown
    since, beside a larger one. A post of one page view did nothing, so it has no `did` to write."""
    await _seed(db, "other", 20_000, "screen_viewed", "'s' || n", VIEW)
    await visit_crud.rebuild(db, "other")
    await db.execute(text("ANALYZE visits"))
    await _seed(db, SITE, 20_000, "screen_viewed", "'s' || n", VIEW)
    await db.execute(text("ANALYZE events"))
    await visit_crud.rebuild(db, SITE)
    if known:
        await db.execute(text("ANALYZE visits"))
    found = {
        name: await _did_cost(db, name)
        for name in ("screen_viewed", "action_performed")
    }
    _say(f"BLOCKS known={known}: {found}")
    assert max(blocks for _, blocks in found.values()) < 200, found


@pytest.mark.parametrize("known", ["control", "other site only", "taken when empty"])
async def test_a_website_the_statistics_never_saw_is_quick_to_read_and_to_erase(
    db: AsyncSession, known: str
) -> None:
    """The planner expects no row of it, whatever it holds: 30,000 visits of one user, analyzed or not."""
    db.add(_app())
    await _seed(db, "other", 30_000, "screen_viewed", "'s' || n", VIEW)
    await derive(db, "other")
    await _seed(db, SITE, 30_000, "screen_viewed", "'s' || n", VIEW)
    await db.execute(text("UPDATE events SET user_id = 'ann' WHERE app_id = 'www'"))
    await visit_crud.rebuild(db, SITE)
    if known == "control":
        await derive(db)
    if known == "taken when empty":
        await db.execute(
            text("CREATE TEMP TABLE kept ON COMMIT DROP AS SELECT * FROM events")
        )
        for table in ("events", "page_views", "visits"):
            await db.execute(text(f"DELETE FROM {table}"))
            await db.execute(text(f"ANALYZE {table}"))
        await db.execute(text("INSERT INTO events SELECT * FROM kept"))
        for app_id in ("other", SITE):
            await visit_crud.rebuild(db, app_id)
    for filters in ({}, {"country": "DE"}, {"saw": "/page/7"}):
        took = {
            name: await _timed(db, run, 15)
            for name, run in _queries(db, **filters).items()
        }
        assert sum(took.values()) < 5, (filters, took)
    erased = await _timed(db, lambda: ErasureCoreService(db).erase("ann", SITE), 60)
    assert erased < 15
    left = await db.scalars(select(Visit.app_id).distinct())
    assert left.all() == ["other"]


@pytest.mark.parametrize("sent", [20, 1000], ids=["beacon post", "key post"])
@pytest.mark.parametrize("visits", [20_000])
@pytest.mark.parametrize("known", [True, False], ids=["control", "unknown"])
async def test_a_full_post_of_actions_is_quick(
    db: AsyncSession, known: bool, visits: int, sent: int
) -> None:
    """The largest post of the beacon, and of a holder of the website's key, each action in another
    visit."""
    await _seed(db, "other", 20_000, "screen_viewed", "'s' || n", VIEW)
    await visit_crud.rebuild(db, "other")
    await db.execute(text("ANALYZE visits"))
    await _seed(db, SITE, visits, "screen_viewed", "'s' || n", VIEW)
    await db.execute(text("ANALYZE events"))
    await visit_crud.rebuild(db, SITE)
    if known:
        await db.execute(text("ANALYZE visits"))
    ids = [
        await _event(db, "action_performed", f"s{n + 1}", NOW, label="x")
        for n in range(sent)
    ]
    took = await _timed(db, lambda: visit_crud.merge(db, SITE, ids), 60)
    _say(f"FULL known={known} visits={visits} sent={sent}: {took}s")
    assert took < 2, took


@pytest.mark.parametrize("wide", [False, True], ids=["control", "wide names"])
async def test_ten_minutes_of_one_sender_leave_the_lists_quick(
    db: AsyncSession, wide: bool
) -> None:
    """60,000 actions, each of another name, 50 to a visit."""
    noise = (
        "(SELECT string_agg(chr(131072 + (random() * 40000)::int), '')"
        " FROM generate_series(1, 200) k WHERE n > 0)"
        if wide
        else "'name ' || n"
    )
    view = "jsonb_build_object('screen', '/', 'view_id', 'v' || n)"
    await _seed(db, SITE, 1200, "screen_viewed", "'s' || n", view)
    await _seed(
        db,
        SITE,
        60_000,
        "action_performed",
        "'s' || (n % 1200 + 1)",
        f"jsonb_build_object('screen', '/', 'label', {noise})",
    )
    await derive(db)
    chosen = last_hours(SITE, 24)
    listed = await _timed(db, lambda: web_crud.visits_by_action(db, chosen))
    temp = await _temp(db, lambda: web_crud.visits_by_action(db, chosen))
    filtered = {
        name: await _timed(db, run)
        for name, run in _queries(db, action="Action: name 5").items()
    }
    _say(f"TEN wide={wide}: list {listed}s, {temp / 1e6:.0f} MB temp, {filtered}")
    assert listed + sum(filtered.values()) < 5, (listed, filtered)


# ── 10. the migration ──


async def test_control_the_migration_goes_down_and_up(real_commits: None) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import settings
    from tests.test_rollback_below_013 import REPO, _alembic

    schema, scripts = "attack_017", str(REPO / "alembic")
    engine = create_async_engine(
        settings.DATABASE_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        await _alembic(engine, scripts, "upgrade", "016_visits_and_page_views")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO visits (app_id, session_id, visitor_id, started_at,"
                    " first_event_id, ended_at, last_event_id, received_at, page_views, actions)"
                    " VALUES ('www', 's', 'd', now(), gen_random_uuid(), now(),"
                    " gen_random_uuid(), now(), 1, 1)"
                )
            )
        for verb, to in (
            ("upgrade", "head"),
            ("downgrade", "016_visits_and_page_views"),
            ("upgrade", "head"),
        ):
            await _alembic(engine, scripts, verb, to)
        async with engine.begin() as conn:
            assert (await conn.execute(text("SELECT did FROM visits"))).all() == [([],)]
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()


# ── 11. every row filters to the visits it counts ──


@pytest.mark.parametrize("seed", range(4))
async def test_control_every_row_leads_to_the_visits_it_counts(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, seed: int
) -> None:
    rng = random.Random(seed)
    odd = ["a", "A", " a", "a / b", "b", "a\nb", "a\r\nb", "a+b%20", "'\"<b>"]
    odd += ["\u202ex", "é", "x" * 700, "".join(rng.choices(WIDE, k=200))]
    odd += ["Direct or unknown", "a, b"]
    keys = (
        *("referrer_host", "utm_source", "utm_medium", "utm_campaign", "country"),
        *("region", "city", "browser", "os", "label", "link_host", "file"),
    )
    ids = []
    for _ in range(250):
        said = {key: rng.choice(odd) for key in keys if rng.random() < 0.6}
        said["screen"] = "/" + rng.choice(odd)
        if rng.random() < 0.3:
            said["status"] = "404"
        if rng.random() < 0.1:
            said["visitor_not_kept"] = "true"
        name = rng.choice(
            ["screen_viewed", "screen_viewed", "page_left", "link_clicked"]
        )
        at = NOW - timedelta(minutes=rng.randrange(1, 1000))
        ids.append(await _event(db, name, f"s{rng.randrange(40)}", at, **said))
    await visit_crud.merge(db, SITE, ids)
    web = WebAnalyticsCoreService(db)
    # _event sends no device type.
    listed = {
        name: rows
        for name, rows in (await web.visits_by(last_hours(SITE, 24))).items()
        if name != "device_type"
    }
    for name, rows in listed.items():
        assert rows, name
        for row in rows:
            found = await web.summary(last_hours(SITE, 24, **{name: row.value}))
            assert (found.visits, found.bounces, found.acted) == (
                row.visits,
                row.bounces,
                row.acted,
            ), (name, row)
            page = await dashboard_client.get(
                "/dashboard/web", params={"app_id": SITE, name: row.value}
            )
            assert page.status_code == 200, (name, row)
            assert "No Visits" not in page.text, (name, row)


# ── 12. names of what was done, beside a rebuild and an erasure ──


@pytest_asyncio.fixture
async def one_at_a_time(real_commits: None) -> AsyncIterator[None]:
    """As tests/test_visit_locks.py `alone`: the workers share one server's connections."""
    with (Path(tempfile.gettempdir()) / "visit-locks").open("w") as held:
        await asyncio.to_thread(fcntl.flock, held, fcntl.LOCK_EX)
        yield
        from app.db.database import async_engine

        await async_engine.dispose()


@pytest.mark.parametrize("seed", range(3))
async def test_control_names_written_at_once_are_those_of_a_rebuild(
    one_at_a_time: None, seed: int
) -> None:
    from app.db.database import AsyncSessionLocal

    rng = random.Random(seed)
    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.commit()

    async def post() -> None:
        events = [
            _sent(
                rng.choice(["screen_viewed", "link_clicked", "action_performed"]),
                f"d{who}",
                f"s{who}",
                label=f"name {rng.randrange(400)}",
            )
            for who in (rng.randrange(6) for _ in range(20))
        ]
        while True:
            async with AsyncSessionLocal() as db:
                try:
                    await _ingest(db, *events)
                except WebsiteBusy:
                    continue
                await db.commit()
                return

    async def rebuild() -> None:
        async with AsyncSessionLocal() as db:
            await visit_crud.rebuild(db, SITE)
            await db.commit()

    async def erase() -> None:
        async with AsyncSessionLocal() as db:
            await ErasureCoreService(db).erase(f"d{rng.randrange(6)}", SITE)
            await db.commit()

    for _ in range(3):
        work = [post() for _ in range(20)] + [rebuild(), erase()]
        rng.shuffle(work)
        results = await asyncio.gather(*work, return_exceptions=True)
        assert not [r for r in results if isinstance(r, BaseException)], results
    async with AsyncSessionLocal() as db:
        found = await _rows(db, Visit)
        await visit_crud.rebuild(db, SITE)
        assert found == await _rows(db, Visit)
        assert any(len(did) == DID_KEPT for did in await db.scalars(select(Visit.did)))
