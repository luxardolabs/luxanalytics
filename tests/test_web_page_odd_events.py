"""The Web and Journey pages agree on odd events: no id, no page, nothing visible, one busy visitor."""

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import counts, derive, last_hours

pytestmark = pytest.mark.db
SITE = "www"


async def _seed(
    db: AsyncSession,
    rows: int,
    who: str,
    visit: str,
    properties: str = "jsonb_build_object('screen', '/')",
    *,
    ago: str = "0 hours",
    name: str = "screen_viewed",
    analyze: bool = True,
) -> None:
    await db.execute(
        text(f"""
        INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
                            device_type, platform, properties)
        SELECT gen_random_uuid(), 'www', '{name}', now() - interval '{ago}' - n * interval '10 ms',
               now() - interval '{ago}' - n * interval '10 ms', {visit}, {who}, 'Desktop', 'web',
               {properties}
        FROM generate_series(1, {rows}) n""")
    )
    if analyze:
        await derive(db)


async def _cost(db: AsyncSession, run: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """Seconds and temp bytes of the statements `run` sends."""
    await db.execute(text("SET LOCAL work_mem = '8MB'"))
    await db.execute(text("SET LOCAL random_page_cost = 1.1"))
    await db.execute(text("SET LOCAL statement_timeout = '10s'"))
    connection = await db.connection()
    statements: list[tuple[str, Any]] = []

    def keep(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> None:
        statements.append((sql, parameters))

    event.listen(connection.sync_connection, "before_cursor_execute", keep)
    began = time.monotonic()
    await run()
    seconds = time.monotonic() - began
    event.remove(connection.sync_connection, "before_cursor_execute", keep)
    temp = 0

    for sql, parameters in statements:
        answer = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters
            )
        ).scalar_one()
        [explained] = json.loads(answer) if isinstance(answer, str) else answer
        temp += explained["Plan"]["Temp Written Blocks"] * 8192
    return {"seconds": seconds, "temp": temp}


async def _returning_seconds(db: AsyncSession, hidden: str) -> float:
    """One visitor's 10,000 stored events that are no kept page view, then 1,500 page views of the
    same visit, on a site of 2,000 one-page visitors. `hidden`: the visitor of those 10,000."""
    await _seed(db, 2_000, "'h' || n", "'h' || n", analyze=False)
    await _seed(db, 10_000, hidden, "'x'", name="page_left", analyze=False)
    await _seed(db, 1_500, "'x'", "'x'")
    c = await _cost(db, lambda: web_crud.returning_visitors(db, last_hours(SITE, 24)))
    return float(c["seconds"])


@pytest.mark.parametrize("hidden", ["'o' || n", "'x'"])
async def test_returning_one_visitor_with_many_leaves(
    db: AsyncSession, hidden: str
) -> None:
    """Control: the same rows, the leaves spread over visitors."""
    assert await _returning_seconds(db, hidden) < 2


@pytest.mark.parametrize("length", [10, 1980])
async def test_visits_by_temp_files_long_paths(db: AsyncSession, length: int) -> None:
    await _seed(
        db,
        20_000,
        "'d' || n",
        "'s' || n",
        f"jsonb_build_object('screen', '/' || n || repeat('a', {length}))",
    )
    size: int = (
        await db.execute(text("SELECT pg_total_relation_size('events')"))
    ).scalar_one()
    c = await _cost(db, lambda: web_crud.visits_by(db, last_hours(SITE, 24)))
    assert c["temp"] <= 5 * size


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


async def _post(client: AsyncClient, visit: str, **fields: Any) -> None:
    """An anonymous visitor's page view, as the beacon posts it."""
    r = await client.post(
        "/api/v2/web/7000000000000001/events",
        json={
            "visitor_id": visit,
            "visitor_kept": True,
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
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
            "Origin": "https://www.example.com",
        },
    )
    assert r.status_code == 204, r.text


async def _dsn(
    client: AsyncClient, session: str, name: str = "screen_viewed", **metadata: str
) -> None:
    r = await client.post(
        "/api/v2/events/7000000000000001",
        json={
            "name": name,
            "timestamp": datetime.now(UTC).isoformat(),
            "session_id": session,
            "metadata": metadata,
        },
        auth=("website_public_id_123456789", ""),
    )
    assert r.status_code < 300, r.text


BLANKS = [" ", "\t", "\n", "\u00a0", "\u3000", "\u200b", "\u3164"]
BLANK_IDS = ["space", "tab", "newline", "nbsp", "ideographic", "zwsp", "hangul"]


@pytest.mark.parametrize("value", BLANKS, ids=BLANK_IDS)
async def test_campaign_of_nothing_visible(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, value: str
) -> None:
    await _post(dashboard_client, "a" * 32, utm_source=value)
    assert (await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24)))[
        "campaign"
    ] == []


@pytest.mark.parametrize("value", BLANKS, ids=BLANK_IDS)
async def test_referrer_of_nothing_visible(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, value: str
) -> None:
    await _dsn(dashboard_client, "s1", device_id="d1", screen="/", referrer_host=value)
    found = (await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24)))[
        "referrer"
    ]
    assert counts(found) == [("Direct or unknown", 1)]


@pytest.mark.parametrize("value", ["", *BLANKS], ids=["empty", *BLANK_IDS])
async def test_page_with_no_visible_name(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, value: str
) -> None:
    await _dsn(dashboard_client, "s1", device_id="d1", screen=value)
    web = WebAnalyticsCoreService(db)
    assert await web.pages(last_hours(SITE, 24)) == []
    assert (await web.visits_by(last_hours(SITE, 24)))["entry"] == []


@pytest.mark.parametrize("between", [None, ""], ids=["control", "empty"])
async def test_transitions_pass_over_a_view_with_no_page(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, between: str | None
) -> None:
    await _dsn(dashboard_client, "s1", device_id="d1", screen="/")
    if between is not None:
        await _dsn(dashboard_client, "s1", device_id="d1", screen=between)
    await _dsn(dashboard_client, "s1", device_id="d1", screen="/two")
    assert (await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))).views == 2
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    assert j["transitions"] == [("/", "/two", 1)]


@pytest.mark.parametrize("device", [{"device_id": "d1"}, {}], ids=["control", "none"])
async def test_no_visit_makes_no_transition(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    device: dict[str, str],
) -> None:
    await _dsn(dashboard_client, "s1", screen="/", **device)
    await _dsn(dashboard_client, "s1", screen="/two", **device)
    s = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    assert len(j["transitions"]) == s.visits, (j["transitions"], s)


@pytest.mark.parametrize("ids", [True, False], ids=["control", "none"])
async def test_time_on_page_of_views_without_a_view_id(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, ids: bool
) -> None:
    for n in range(3):
        view = {"view_id": f"v{n}"} if ids else {}
        await _dsn(dashboard_client, f"s{n}", device_id=f"d{n}", screen="/", **view)
        await _dsn(
            dashboard_client,
            f"s{n}",
            "page_left",
            device_id=f"d{n}",
            screen="/",
            visible_ms="10000",
            **view,
        )
    s = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    assert s.median_seconds == 10.0


@pytest.mark.parametrize("screen", [None, "", "/"], ids=["absent", "empty", "control"])
async def test_time_on_no_page(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, screen: str | None
) -> None:
    await _dsn(dashboard_client, "s1", device_id="d1", screen="/", view_id="v1")
    await _dsn(
        dashboard_client,
        "s1",
        "page_left",
        device_id="d1",
        view_id="v1",
        visible_ms="10000",
        **({} if screen is None else {"screen": screen}),
    )
    web = WebAnalyticsCoreService(db)
    [page] = await web.pages(last_hours(SITE, 24))
    assert (await web.summary(last_hours(SITE, 24))).median_seconds == page[
        "median_seconds"
    ]


@pytest.mark.parametrize("ids", ["d1", ""], ids=["control", "empty"])
async def test_empty_ids_make_no_visit(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, ids: str
) -> None:
    await _dsn(dashboard_client, ids, device_id=ids, screen="/")
    s = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    assert (s.visitors, s.visits) == ((1, 1) if ids else (0, 0))


@pytest.mark.parametrize("length", [1900, 2500])
async def test_flow_of_long_stored_paths(
    db: AsyncSession, site: App, length: int
) -> None:
    """A legacy or dirty row: ingest cuts a screen to 2000 bytes."""
    long = "/" + "a" * length
    for n, path in enumerate(("/", long, "/z")):
        await _seed(
            db,
            1,
            "'d'",
            "'s'",
            f"jsonb_build_object('screen', '{path}')",
            ago=f"{10 - n} minutes",
        )
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    pages = {
        p["path"] for p in await WebAnalyticsCoreService(db).pages(last_hours(SITE, 24))
    }
    assert {name for name, _ in j["popular_screens"]} == pages


@pytest.mark.parametrize("ids", [True, False], ids=["control", "none"])
async def test_loads_of_views_without_a_view_id(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, ids: bool
) -> None:
    for n in range(3):
        view = {"view_id": f"v{n}"} if ids else {}
        await _dsn(
            dashboard_client,
            f"s{n}",
            "page_left",
            device_id=f"d{n}",
            screen="/",
            load_ms="100",
            **view,
        )
    rows = await WebAnalyticsCoreService(db).page_timings(last_hours(SITE, 24))
    assert [r["loads"] for r in rows] == [3, 3]


@pytest.mark.parametrize("pad", [0, 200])
async def test_padded_label(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, pad: int
) -> None:
    await _dsn(
        dashboard_client,
        "s1",
        device_id="d1",
        screen="/",
        referrer_host=" " * pad + "a.example",
    )
    found = (await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24)))[
        "referrer"
    ]
    assert counts(found) == [("a.example", 1)]


async def test_most_viewed_page_agrees(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for path in ("/c", "/b", "/a"):
        await _post(dashboard_client, uuid4().hex, path=path)
    j = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )
    pages = await WebAnalyticsCoreService(db).pages(last_hours(SITE, 24))
    assert [n for n, _ in j["popular_screens"]] == [p["path"] for p in pages]
