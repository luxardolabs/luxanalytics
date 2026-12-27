"""What the Web page's queries cost on ordinary traffic and on values made to be dear, and names that
draw nothing."""

import json
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.visible_text import blank
from app.crud.web_crud import web_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import derive, heavy_turn, last_hours

pytestmark = pytest.mark.db
SITE = "www"

VIEW = """jsonb_build_object('screen', '/page/' || (n % 400), 'view_id', 'view' || n,
 'browser', 'Chrome', 'browser_version', '140', 'os', 'Windows', 'country', 'Germany',
 'region', 'Region ' || (n % 40), 'city', 'City ' || (n % 200),
 'referrer_host', 'host' || (n % 90) || '.example', 'utm_source', 'news',
 'utm_medium', 'mail', 'utm_campaign', 'c' || (n % 30))"""
LEAVE = """jsonb_build_object('screen', '/page/' || (n % 400), 'view_id', 'view' || n,
 'browser', 'Chrome', 'browser_version', '140', 'os', 'Windows', 'country', 'Germany',
 'visible_ms', (n % 60000)::text, 'load_ms', (n % 3000)::text, 'ttfb_ms', (n % 900)::text,
 'lcp_ms', (n % 4000)::text, 'inp_ms', (n % 300)::text, 'cls', '0.0123')"""


HEAVY = {
    "test_the_web_page_is_quick_on_a_busy_site",
    "test_large_events_cost_the_page_nothing",
}


@pytest.fixture(autouse=True)
def in_turn(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.function.__name__ in HEAVY:
        with heavy_turn():
            yield
    else:
        yield


async def _seed(
    db: AsyncSession,
    rows: int,
    who: str,
    visit: str,
    properties: str = VIEW,
    name: str = "screen_viewed",
) -> None:
    await db.execute(
        text(f"""
        INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
                            device_type, platform, properties)
        SELECT gen_random_uuid(), 'www', '{name}', now() - n * interval '100 ms',
               now() - n * interval '100 ms', {visit}, {who}, 'Desktop', 'web', {properties}
        FROM generate_series(1, {rows}) n""")
    )


async def _settle(db: AsyncSession) -> None:
    await derive(db)
    await db.execute(text("SET LOCAL work_mem = '8MB'"))


async def _temp(db: AsyncSession, run: Callable[[], Awaitable[Any]]) -> int:
    """Temp bytes the statements of `run` write."""
    connection = await db.connection()
    sent: list[tuple[str, Any]] = []

    def keep(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> None:
        sent.append((sql, parameters))

    event.listen(connection.sync_connection, "before_cursor_execute", keep)
    await run()
    event.remove(connection.sync_connection, "before_cursor_execute", keep)
    total = 0
    for sql, parameters in sent:
        answer = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters
            )
        ).scalar_one()
        [explained] = json.loads(answer) if isinstance(answer, str) else answer
        total += explained["Plan"]["Temp Written Blocks"] * 8192
    return total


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


def _queries(
    db: AsyncSession, **filters: str
) -> dict[str, Callable[[], Awaitable[Any]]]:
    paths = [f"/page/{n}" for n in range(50)]
    return {
        "view_counts": lambda: web_crud.view_counts(
            db, last_hours(SITE, 24, **filters)
        ),
        "returning": lambda: web_crud.returning_visitors(
            db, last_hours(SITE, 24, **filters)
        ),
        "visit_counts": lambda: web_crud.visit_counts(
            db, last_hours(SITE, 24, **filters)
        ),
        "visits_by": lambda: web_crud.visits_by(db, last_hours(SITE, 24, **filters)),
        "pages": lambda: web_crud.pages(db, last_hours(SITE, 24, **filters)),
        "transitions": lambda: web_crud.transitions(
            db, last_hours(SITE, 24, **filters)
        ),
        "time_site": lambda: web_crud.time_on_page(db, last_hours(SITE, 24, **filters)),
        "time_pages": lambda: web_crud.time_on_page(
            db, last_hours(SITE, 24, **filters), paths
        ),
        "page_timings": lambda: web_crud.page_timings(
            db, last_hours(SITE, 24, **filters)
        ),
        "timeline": lambda: web_crud.timeline(
            db, last_hours(SITE, 24, **filters), "1hour"
        ),
        "missing": lambda: web_crud.visits_by_missing_page(
            db, last_hours(SITE, 24, **filters)
        ),
        "actions": lambda: web_crud.visits_by_action(
            db, last_hours(SITE, 24, **filters)
        ),
        "visits": lambda: web_crud.visits(
            db, last_hours(SITE, 24, **filters), skip=0, limit=10
        ),
    }


async def _measure(db: AsyncSession, **filters: str) -> dict[str, float]:
    found = {}
    for name, run in _queries(db, **filters).items():
        began = time.monotonic()
        await run()
        found[name] = round(time.monotonic() - began, 2)
    return found


# Drawn as nothing, three bytes, and near the end of the characters SQL trims: the dearest to trim.
UNSEEN = "chr(65532)"


async def _padded_cost(db: AsyncSession, unit: str, keys: tuple[str, ...]) -> float:
    """Seconds of every query over page views whose `keys` are padded with `unit`."""
    await db.execute(text("DELETE FROM events"))
    pads = 660 if keys == ("screen",) else 5300
    padded = ", ".join(f"'{key}', repeat({unit}, {pads}) || '/'" for key in keys)
    page = "" if "screen" in keys else "'screen', '/', "
    for name in ("screen_viewed", "page_left"):
        await _seed(
            db,
            5000 if keys == ("screen",) else 1000,
            "'d' || n",
            "'s' || n",
            f"jsonb_build_object({page}{padded}, 'load_ms', '5', 'visible_ms', '5')",
            name,
        )
    await _settle(db)
    return sum((await _measure(db)).values())


@pytest.mark.parametrize(
    "keys",
    [("screen",), ("country", "city", "region", "referrer_host")],
    ids=["paths", "labels"],
)
async def test_padding_costs_what_letters_do(
    db: AsyncSession, keys: tuple[str, ...]
) -> None:
    """Values as long as ingest keeps them, beside letters of the same length in bytes."""
    letters = await _padded_cost(db, "'aaa'", keys)
    found = await _padded_cost(db, UNSEEN, keys)
    # A second apart is a busy machine; a value read again for each comparison costs many.
    assert found < 2 * letters + 1, (letters, found)


async def test_large_events_cost_the_page_nothing(db: AsyncSession) -> None:
    """6,000 page views, one address's minute, each with 64 KB of properties no figure reads: no
    query unpacks them, or together they would take many seconds."""
    filler = ", ".join(f"'x{k}', repeat('a', 16000)" for k in range(4))
    await _seed(
        db, 6000, "'d' || n", "'s' || n", f"jsonb_build_object('screen', '/', {filler})"
    )
    await _settle(db)
    found = await _measure(db)
    assert sum(found.values()) < 3, found


@pytest.mark.parametrize("length", [10, 16_000])
async def test_temp_files_of_long_view_ids(db: AsyncSession, length: int) -> None:
    await _seed(
        db,
        6000,
        "'d' || n",
        "'s' || n",
        f"""jsonb_build_object('screen', '/', 'view_id', n || repeat('a', {length}),
                               'visible_ms', '5', 'load_ms', '5')""",
        "page_left",
    )
    await _settle(db)
    size: int = (
        await db.execute(text("SELECT pg_total_relation_size('events')"))
    ).scalar_one()
    for run in (
        lambda: web_crud.time_on_page(db, last_hours(SITE, 24)),
        lambda: web_crud.page_timings(db, last_hours(SITE, 24)),
    ):
        written = await _temp(db, run)
        assert written <= 5 * size, f"{written:,} bytes written, {size:,} stored"


async def test_the_web_page_is_quick_on_a_busy_site(db: AsyncSession) -> None:
    """150,000 ordinary page views in 50,000 visits: everything the page asks for, together."""
    await _seed(db, 150_000, "'d' || (n % 40000)", "'s' || (n / 3)")
    await _settle(db)
    runs = [await _measure(db) for _ in range(2)]
    assert min(sum(run.values()) for run in runs) < 6, str(runs)
    for filters in (
        {"saw": "/page/7"},
        {"country": "Germany", "referrer": "host7.example"},
        {"country": "Germany"},
    ):
        runs = [await _measure(db, **filters) for _ in range(2)]
        assert min(sum(run.values()) for run in runs) < 6, (filters, str(runs))


async def _post(client: AsyncClient, visit: str, **fields: Any) -> None:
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


@pytest.mark.parametrize(
    "value",
    ["\u200b", "\u061c", "\u180e", "\x01", "\x7f", "\ufffb", "\U000e0020"],
    ids=["control", "alm", "mvs", "soh", "del", "annotation", "tag"],
)
async def test_campaign_of_nothing_drawn(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, value: str
) -> None:
    """An anonymous post; app.core.visible_text.blank calls each of these blank."""
    assert blank(value)
    await _post(dashboard_client, "a" * 32, utm_source=value)
    assert (await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24)))[
        "campaign"
    ] == []


@pytest.mark.parametrize("pad", [1, 500])
async def test_page_shown_with_no_name(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, pad: int
) -> None:
    """Padded past the cut, a path that has a name is listed as nothing."""
    r = await dashboard_client.post(
        "/api/v2/events/7000000000000001",
        json={
            "name": "screen_viewed",
            "timestamp": datetime.now(UTC).isoformat(),
            "session_id": "s1",
            "metadata": {"device_id": "d1", "screen": " " * pad + "/a"},
        },
        auth=("website_public_id_123456789", ""),
    )
    assert r.status_code < 300, r.text
    assert all(
        not blank(page["path"])
        for page in await WebAnalyticsCoreService(db).pages(last_hours(SITE, 24))
    )
