"""The Web page and a website's Journey under hostile data: what an anonymous poster or a
DSN holder stores, against what docs/web-analytics.md says the figures mean and what a page costs."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.app_crud import app_crud
from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from app.services.views.dashboard_view_service import sankey_chart_config
from tests.website_rows import counts, derive, last_hours

pytestmark = pytest.mark.db
SITE = "www"


async def _seed(db: AsyncSession, rows: int, who: str, properties: str) -> None:
    """`rows` page views; `who` is the SQL of each one's visitor and visit id."""
    await db.execute(
        text(f"""
        INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
                            device_type, platform, properties)
        SELECT gen_random_uuid(), 'www', 'screen_viewed', now() - n * interval '10 ms',
               now() - n * interval '10 ms', {who}, {who}, 'Desktop', 'web', {properties}
        FROM generate_series(1, {rows}) n""")
    )
    await derive(db)


# ── cost ──


@pytest.mark.parametrize("visitors", [10_000, 200])
async def test_returning_visitors_cost_does_not_multiply(
    db: AsyncSession, visitors: int
) -> None:
    """50,000 page views, one visit each visitor: many visitors, and few with many views each."""
    await _seed(
        db, 50_000, f"'d' || (n % {visitors})", "jsonb_build_object('screen', '/')"
    )
    await db.execute(text("SET LOCAL statement_timeout = '2s'"))
    assert await web_crud.returning_visitors(db, last_hours(SITE, 24)) == 0


@pytest.mark.parametrize("length", [100, 15_200])
async def test_visits_by_temp_files_stay_near_the_size_of_the_data(
    db: AsyncSession, length: int
) -> None:
    """6,000 views, one address's allowance for a minute. Long values compress to nothing in the
    table, and a sort would write them out whole for every visit (length 100 is the control)."""
    long_values = ", ".join(
        f"'{key}', n || repeat('a', {length})"
        for key in ("country", "city", "referrer_host", "utm_source")
    )
    await _seed(
        db, 6000, "'d' || n", f"jsonb_build_object('screen', '/', {long_values})"
    )
    table: int = (
        await db.execute(text("SELECT pg_total_relation_size('events')"))
    ).scalar_one()
    statements: list[tuple[str, Any]] = []
    connection = await db.connection()

    def keep(_conn: Any, _cursor: Any, sql: str, parameters: Any, *_: Any) -> None:
        statements.append((sql, parameters))

    event.listen(connection.sync_connection, "before_cursor_execute", keep)
    await web_crud.visits_by(db, last_hours(SITE, 24))
    event.remove(connection.sync_connection, "before_cursor_execute", keep)
    *_, (sql, parameters) = statements
    answer = await connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters
    )
    plan = answer.scalar_one()
    [explained] = json.loads(plan) if isinstance(plan, str) else plan
    written = explained["Plan"]["Temp Written Blocks"] * 8192
    assert written <= 5 * table, f"{written:,} bytes of temp files, {table:,} stored"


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


CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


async def _post(
    client: AsyncClient, visitor: str, visit: str, kept: bool = True, **fields: Any
) -> None:
    r = await client.post(
        "/api/v2/web/7000000000000001/events",
        json={
            "visitor_id": visitor,
            "visitor_kept": kept,
            "session_id": visit,
            "events": [
                {
                    "id": uuid4().hex,
                    "type": "view",
                    "view_id": uuid4().hex,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "path": "/",
                    **fields,
                }
            ],
        },
        headers={"User-Agent": CHROME, "Origin": "https://www.example.com"},
    )
    assert r.status_code == 204, r.text


async def _dsn(
    client: AsyncClient,
    session: str,
    device: str,
    name: str = "screen_viewed",
    **metadata: str,
) -> None:
    r = await client.post(
        "/api/v2/events/7000000000000001",
        json={
            "name": name,
            "timestamp": datetime.now(UTC).isoformat(),
            "session_id": session,
            "metadata": {"device_id": device, **metadata},
        },
        auth=("website_public_id_123456789", ""),
    )
    assert r.status_code < 300, r.text


# ── figures ──


async def test_returning_needs_two_visits(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(dashboard_client, "a" * 32, "b" * 32)
    await _post(dashboard_client, "a" * 32, "c" * 32, kept=False)
    s = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    assert (s.visits, s.returning) == (1, 0)


async def test_blank_campaign(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(dashboard_client, "a" * 32, "b" * 32, utm_source=" ")
    assert (await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24)))[
        "campaign"
    ] == []


async def test_empty_referrer(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _dsn(
        dashboard_client,
        "s1",
        "d1",
        screen="/",
        referrer_host="",
        utm_source="",
        utm_medium="",
    )
    v = await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24))
    assert (counts(v["referrer"]), v["campaign"]) == ([("Direct or unknown", 1)], [])


async def test_timeline_adds_up(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _dsn(dashboard_client, "s1", "d1", screen="/")
    await _dsn(dashboard_client, "s1", "d1", note="no screen")
    points = await WebAnalyticsCoreService(db).timeline(last_hours(SITE, 24))
    s = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    assert sum(p.views for p in points) == s.views


async def test_journey_views_column(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for n in range(5):
        await _dsn(dashboard_client, f"s{n}", f"d{n}", screen="/", view_id=f"v{n}")
    await _dsn(
        dashboard_client,
        "s1",
        "d1",
        name="page_left",
        screen="/",
        view_id="v1",
        visible_ms="3000",
    )
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    assert j["dwell_times"][0]["visits"] == j["popular_screens"][0][1]


async def test_unkept_not_in_transitions(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(dashboard_client, "a" * 32, "b" * 32)
    await _post(dashboard_client, "d" * 32, "e" * 32, kept=False)
    await _post(dashboard_client, "d" * 32, "e" * 32, kept=False, path="/two")
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    assert j["transitions"] == []


async def test_mobile_sankey_label_unchanged(db: AsyncSession) -> None:
    label = sankey_chart_config([], [])["series"][0]["label"]
    assert label == {"color": "#e2e8f0", "fontSize": 12, "formatter": "{b}"}


NASTY = "/\"'><img src=x onerror=alert(1)>{{7*7}}${1}"


async def test_control_hostile_values(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    keys = (
        "referrer_host",
        "utm_source",
        "country",
        "city",
        "region",
        "browser",
        "os",
        "device_type",
    )
    huge = dict.fromkeys(
        ("visible_ms", "load_ms", "lcp_ms", "inp_ms", "ttfb_ms", "cls"),
        "999999999999.999999",
    )
    for n in range(3):
        await _dsn(
            dashboard_client,
            "s",
            "d",
            screen=f"{NASTY}{n}",
            **dict.fromkeys(keys, NASTY),
        )
        await _dsn(
            dashboard_client, "s", "d", name="page_left", screen=f"{NASTY}{n}", **huge
        )
        await _dsn(dashboard_client, "", "", screen="", **dict.fromkeys(huge, "1e999"))
    # legacy rows: properties that are no object, nulls everywhere
    for value in (
        "null",
        "[]",
        '"text"',
        "3",
        '{"screen": {"a": 1}}',
        '{"screen": null}',
    ):
        for name in ("screen_viewed", "page_left"):
            await db.execute(
                text(
                    "INSERT INTO events (id, app_id, name, timestamp, received_at, properties) "
                    "VALUES (gen_random_uuid(), 'www', :n, now(), now(), CAST(:v AS jsonb))"
                ),
                {"n": name, "v": value},
            )
    for path in (
        "web",
        "web/content",
        "journey",
        "journey/content",
        "events",
        "explorer",
        "features",
        "overview",
    ):
        for hours in (0, 1, 87600):
            r = await dashboard_client.get(
                f"/dashboard/{path}?app_id={SITE}&hours={hours}"
            )
            assert r.status_code == 200, (path, hours, r.text[:300])
            assert "<img src=x" not in r.text, path


async def test_control_signed_out_and_odd_selection(
    client: AsyncClient, site: App
) -> None:
    for path in ("web", "web/content", "journey"):
        r = await client.get(f"/dashboard/{path}?app_id={SITE}")
        assert r.status_code in (303, 401), path
        assert "Visitors" not in r.text


async def test_control_odd_cookies(dashboard_client: AsyncClient, site: App) -> None:
    for value in ("%00", "%ED%A0%80", "%FF", "x" * 3000, "%27%3B--"):
        dashboard_client.cookies.set("analytics_app_id", value)
        for path in ("/apps/", "/data/", "/dashboard/web", "/dashboard/journey"):
            assert (await dashboard_client.get(path)).status_code == 200, (
                value[:9],
                path,
            )
    for query in ("app_id=%00", "app_id=%ED%A0%80", "app_id=www&hours=-1"):
        r = await dashboard_client.get(f"/dashboard/web?{query}")
        assert r.status_code < 500, query


async def test_control_live_over_deleted(db: AsyncSession, site: App) -> None:
    site.deleted_at = datetime.now(UTC)
    await db.flush()
    db.add(
        App(
            id=uuid4(),
            public_id="q",
            project_id="8",
            app_id=SITE,
            name="n",
            kind=AppKind.MOBILE,
        )
    )
    await db.flush()
    assert await app_crud.kind_of(db, SITE) is AppKind.MOBILE
