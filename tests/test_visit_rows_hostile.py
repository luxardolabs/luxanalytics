"""A website's visit and page view rows under odd events, concurrent work and heavy senders."""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.crud.visit_crud import visit_crud
from app.crud.web_crud import web_crud
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.schemas.app_schema import AppCreate
from app.schemas.event_schema import EventCreate
from app.services.core.app_core_service import AppCoreService
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.event_core_service import EventCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.test_visit_rows import NOW, SITE, _app, _rows, _sent
from tests.website_rows import heavy_turn, last_hours

pytestmark = pytest.mark.db


HEAVY = {
    "test_one_persons_many_visits_are_erased_and_purged_in_time",
    "test_a_post_reads_its_own_events_only",
}


@pytest.fixture(autouse=True)
def in_turn(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.function.__name__ in HEAVY:
        with heavy_turn():
            yield
    else:
        yield


async def _ingest(db: AsyncSession, *events: dict[str, Any], app: str = SITE) -> None:
    await EventCoreService(db).ingest(app, {"events": list(events)}, "198.51.100.1")


def _stored(visit: str | None, who: str, at: datetime, **more: Any) -> dict[str, Any]:
    return {
        "id": uuid4(),
        "app_id": SITE,
        "name": "screen_viewed",
        "timestamp": at,
        "received_at": at,
        "session_id": visit,
        "device_id": who,
        "properties": {"screen": "/"},
        **more,
    }


# ── erasure ──


@pytest.mark.parametrize(
    ("visit", "device"),
    [("s1", "d1"), (None, "d1"), ("", "d1"), (None, "")],
    ids=["control", "none", "empty", "no device either"],
)
async def test_erasing_a_user_leaves_no_page_view_of_theirs(
    db: AsyncSession, visit: str | None, device: str
) -> None:
    db.add(_app())
    await db.flush()
    event = _sent(user="ann@example.com", visitor=device, screen="/orders/ann-smith")
    event["session_id"] = visit
    await _ingest(db, event)
    assert len(await _rows(db, PageView)) == 1
    await ErasureCoreService(db).erase("ann@example.com", None)
    assert await db.scalar(select(func.count()).select_from(Event)) == 0
    assert (await db.execute(select(PageView.visitor_id, PageView.path))).all() == []


@pytest.mark.parametrize("racing", [False, True], ids=["control", "racing"])
async def test_an_erasure_beside_a_post_leaves_no_row_without_an_event(
    real_commits: None, racing: bool
) -> None:
    from app.db.database import AsyncSessionLocal

    async def erase() -> None:
        async with AsyncSessionLocal() as db:
            await ErasureCoreService(db).erase("ann", SITE)
            await db.commit()

    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.flush()
        await _ingest(db, _sent(visitor="d1", visit="before"))
        await db.commit()
    async with AsyncSessionLocal() as post:
        await _ingest(post, _sent(visitor="d2", visit="new", user="ann"))
        if not racing:
            await post.commit()
        erasing = asyncio.create_task(erase())
        await asyncio.wait({erasing}, timeout=0.5)
        assert erasing.done() is not racing
        await post.commit()
        await erasing
    async with AsyncSessionLocal() as db:
        left = (await db.scalars(select(Visit.session_id))).all()
        events = (await db.scalars(select(Event.session_id))).all()
    assert left == events == ["before"]


# ── figures ──


@pytest.mark.parametrize("ago", [30, 90], ids=["control", "straddles the start"])
async def test_a_visitor_with_an_earlier_visit_is_not_shown_as_new(
    db: AsyncSession, ago: int
) -> None:
    """The second visit began `ago` minutes ago and is still going; the page shows the last hour."""
    db.add(_app())
    await db.flush()
    await db.execute(
        insert(Event),
        [
            _stored("first", "ann", NOW - timedelta(days=3)),
            _stored("second", "ann", NOW - timedelta(minutes=ago)),
            _stored("second", "ann", NOW - timedelta(minutes=10)),
        ],
    )
    await visit_crud.rebuild(db, SITE)
    summary = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 1))
    assert (summary.visitors, summary.returning) == (1, 1)


# ── rebuild ──


@pytest.mark.parametrize("during", [False, True], ids=["control", "during"])
async def test_events_posted_while_their_website_is_registered_are_counted(
    real_commits: None, during: bool
) -> None:
    from app.db.database import AsyncSessionLocal

    new = AppCreate(
        app_id=SITE, name="Site", kind=AppKind.WEB, allowed_hosts=["www.example.com"]
    )
    async with AsyncSessionLocal() as owner, AsyncSessionLocal() as post:
        if not during:
            await _ingest(post, _sent())
            await post.commit()
        assert await AppCoreService(owner).create_app(new)
        posting = asyncio.create_task(_ingest(post, _sent())) if during else None
        if posting:
            await asyncio.wait({posting}, timeout=0.5)
            assert not posting.done()
        await owner.commit()
        if posting:
            await posting
            await post.commit()
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(Event)) == 1
        assert len(await _rows(db, Visit)) == 1


@pytest.mark.parametrize("deleted", [False, True], ids=["control", "deleted"])
async def test_the_script_writes_the_rows_of_every_website(
    real_commits: None, deleted: bool
) -> None:
    """Run as documented, in a process that never imports app.main."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await _ingest(db, _sent())
        app = _app()
        db.add(app)
        await db.flush()
        if deleted:
            await AppCoreService(db).delete_app(SITE)
        await db.commit()
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "app.scripts.rebuild_visits"],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    async with AsyncSessionLocal() as db:
        if deleted:
            await AppCoreService(db).restore_app(SITE)
            await db.commit()
        assert len(await _rows(db, Visit)) == 1, done.stdout


@pytest.mark.parametrize("crosses", [False, True], ids=["control", "crosses midnight"])
async def test_a_rebuild_after_a_purge_makes_only_what_crossed_midnight(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, crosses: bool
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add(_app())
    await db.flush()
    midnight = datetime.combine(
        (NOW - timedelta(days=30)).date(), datetime.min.time(), UTC
    )
    landing = {"screen": "/", "referrer_host": "search.example"}
    await db.execute(
        insert(Event),
        [
            _stored(
                "late" if crosses else "other",
                "ann",
                midnight - timedelta(minutes=5),
                properties=landing,
            ),
            _stored(
                "late",
                "ann",
                midnight + timedelta(minutes=5),
                properties={"screen": "/b"},
            ),
        ],
    )
    await visit_crud.rebuild(db, SITE)
    day = (midnight - timedelta(days=1)).date()
    assert await RetentionCoreService(db).purge_day(SITE, day, NOW) == 1
    before = [await _rows(db, table) for table in (PageView, Visit)]
    await visit_crud.rebuild(db, SITE)
    after = [await _rows(db, table) for table in (PageView, Visit)]
    assert after[0] == before[0]
    [visit] = (await db.scalars(select(Visit))).all()
    assert (visit.session_id, visit.entry) == ("late", "/b")
    assert (before[1] == []) is crosses


async def test_a_rebuild_of_one_website_lets_another_ones_posts_in(
    real_commits: None,
) -> None:
    """The script's promise: during a website's transaction *its* beacon's posts wait."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add_all([_app(), _app("other"), _app("phone", AppKind.MOBILE)])
        await db.commit()
    async with AsyncSessionLocal() as owner:
        await visit_crud.rebuild(owner, SITE)
        async with AsyncSessionLocal() as post:  # the control: a phone's post goes in
            async with asyncio.timeout(5):
                await _ingest(post, _sent(), app="phone")
            await post.rollback()
        async with AsyncSessionLocal() as post:
            async with asyncio.timeout(5):
                await _ingest(post, _sent(), app="other")


# ── cost ──


async def _mean_merge(db: AsyncSession, count: int) -> tuple[float, str]:
    ids = [uuid4() for _ in range(count)]
    now = datetime.now(UTC)
    await db.execute(insert(Event), [_stored(f"n{i}", f"n{i}", now, id=i) for i in ids])
    times = []
    for _ in range(3):
        began = time.monotonic()
        async with db.begin_nested() as nested:
            await visit_crud.merge(db, SITE, ids)
            await nested.rollback()
        times.append(time.monotonic() - began)
    listed = ", ".join(f"'{i}'" for i in ids)
    plan = await db.execute(
        text(
            "EXPLAIN SELECT * FROM events WHERE app_id = 'www' "
            f"AND name != 'script_failed' AND id IN ({listed})"
        )
    )
    return min(times), str(plan.scalars().first())


@pytest.mark.parametrize("count", [1, 5, 20])
async def test_a_post_reads_its_own_events_only(db: AsyncSession, count: int) -> None:
    """A website newer than the table's statistics (autovacuum refreshes them after a tenth of the
    table has changed) beside 200,000 events of a phone app."""
    db.add(_app())
    await db.flush()
    seed = """INSERT INTO events (id, app_id, name, timestamp, received_at, session_id, device_id,
        platform, properties) SELECT gen_random_uuid(), '{app}', 'screen_viewed', now(), now(),
        's' || n, 'd' || n, 'web', '{{"screen": "/"}}' FROM generate_series(1, {n}) n"""
    await db.execute(text(seed.format(app="phone", n=200_000)))
    await db.execute(text("ANALYZE events"))
    fresh, _ = await _mean_merge(db, count)
    await db.execute(text(seed.format(app=SITE, n=19_000)))
    stale, stale_plan = await _mean_merge(db, count)
    await db.execute(text("ANALYZE events"))
    known, known_plan = await _mean_merge(db, count)
    found = (fresh, stale, stale_plan, known, known_plan)
    # Reading the website's 19,000 events takes far longer than the floor.
    assert stale < max(5 * known, 0.1), found


@pytest.mark.parametrize(
    "unit", ["a", "\ufffc", "a\ufffc"], ids=["a", "blank", "mixed"]
)
async def test_a_batch_of_long_labels_is_cheap_to_merge(
    db: AsyncSession, unit: str
) -> None:
    """One DSN post under 10 MB."""
    db.add(_app())
    await db.flush()
    long = (unit * 16_000).encode()[:9_000].decode(errors="ignore")
    events = [_sent(visit=f"s{n}", view_id="v", country=long) for n in range(1000)]
    began = time.monotonic()
    await _ingest(db, *events)
    took = time.monotonic() - began
    ids = list((await db.scalars(select(Event.id))).all())
    began = time.monotonic()
    await visit_crud.merge(db, SITE, ids)
    merge = time.monotonic() - began
    assert merge < 2, (took, merge)


# ── odd events ──

WIDE = "\U00010348" * 255


@pytest.mark.parametrize(
    ("top", "said"),
    [
        ({}, {}),
        ({"session_id": WIDE}, {"device_id": WIDE, "view_id": WIDE}),
        ({}, {"screen": "/" + "\U00010348" * 499, "view_id": "x" * 16_000}),
        ({}, {"status": "599", "visible_ms": "9" * 12 + "." + "9" * 30}),
        ({}, {"status": "200\n", "visible_ms": "5\n", "cls": "0." + "0" * 29 + "1"}),
        ({}, {"visitor_not_kept": "", "app_id": "x", "view_key": "y", "path": "z"}),
        ({}, {"country": "\n\n", "city": "a\nb", "os": "\u0301", "browser": "\\"}),
        ({"timestamp": "2000-01-01T00:00:00Z"}, {"load_ms": "-1", "lcp_ms": "1e5"}),
        ({"session_id": "\u0001"}, {"device_id": " ", "screen": "\u00a0"}),
    ],
)
async def test_no_event_fails_its_post(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    top: dict[str, Any],
    said: dict[str, str],
) -> None:
    app = _app()
    app.public_id, app.project_id = "website_public_id_123456789", "7000000000000001"
    db.add(app)
    await db.flush()
    events = []
    for name in ("screen_viewed", "page_left", "page_left", "link_clicked"):
        event = {**_sent(name), **top}
        event["metadata"].update(said)
        event.pop("user_id")
        events.append(event)
    answer = await dashboard_client.post(
        "/api/v2/events/7000000000000001",
        json={"events": events},
        auth=("website_public_id_123456789", ""),
    )
    assert answer.status_code < 300, answer.text
    before = [await _rows(db, table) for table in (PageView, Visit)]
    await visit_crud.rebuild(db, SITE)
    assert [await _rows(db, table) for table in (PageView, Visit)] == before


@pytest.mark.parametrize("dirty", ["null", "[1]", '"x"', '{"screen": {"a": [1]}}', "5"])
async def test_dirty_properties_rebuild(db: AsyncSession, dirty: str) -> None:
    await db.execute(insert(Event), [_stored("s", "d", NOW)])
    await db.execute(text(f"UPDATE events SET properties = '{dirty}'::jsonb"))
    await visit_crud.rebuild(db, SITE)
    assert len(await _rows(db, Visit)) == 1
    await web_crud.visits_by(db, last_hours(SITE, 24))


# ── deadlocks ──


@pytest.mark.parametrize("attempt", range(3))
async def test_posts_beside_a_purge_do_not_deadlock(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    """Departures for page views 40 days old, sent while the day they began in is purged."""
    from app.db.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    old = NOW - timedelta(days=40)
    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.execute(
            text("""INSERT INTO events (id, app_id, name, timestamp, received_at, session_id,
            device_id, platform, properties) SELECT gen_random_uuid(), 'www', 'screen_viewed',
            :old, :old, 's' || n % 7, 'd' || n % 3, 'web',
            jsonb_build_object('screen', '/', 'view_id', 'v' || n)
            FROM generate_series(1, 20000) n"""),
            {"old": old},
        )
        await visit_crud.rebuild(db, SITE)
        await db.commit()

    async def post(turn: int) -> None:
        for lap in range(4):
            async with AsyncSessionLocal() as db:
                leaves = [
                    _sent(
                        "page_left",
                        f"d{n % 3}",
                        f"s{n % 7}",
                        view_id=f"v{n}",
                        visible_ms="1",
                    )
                    for n in range(1 + turn + lap, 20000, 97)
                ]
                await visit_post(db, leaves)

    async def visit_post(db: AsyncSession, leaves: list[dict[str, Any]]) -> None:
        await EventCoreService(db).create_events(
            SITE, [EventCreate.model_validate(leave) for leave in leaves]
        )
        await db.commit()

    async def purge() -> None:
        await asyncio.sleep(0.05 * attempt)
        async with AsyncSessionLocal() as db:
            await RetentionCoreService(db).purge_day(SITE, old.date(), NOW)
            await db.commit()

    results = await asyncio.gather(
        *(post(turn) for turn in range(4)), purge(), return_exceptions=True
    )
    failed = [str(r) for r in results if isinstance(r, BaseException)]
    # A post that waits a second for another's row is refused, as a busy machine makes them do.
    assert [e[:300] for e in failed if "lock timeout" not in e] == []


async def test_one_persons_many_visits_are_erased_and_purged_in_time(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DSN holder puts one user id on 60,000 visits, beside as many of others; stale statistics."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add(_app())
    await db.flush()
    for who, at in (("ann", NOW), ("bob", NOW - timedelta(days=40))):
        await db.execute(
            text("""INSERT INTO events (id, app_id, name, timestamp, received_at, session_id,
            device_id, user_id, platform, properties) SELECT gen_random_uuid(), 'www',
            'screen_viewed', :at, :at, :who || n, :who || n, :who, 'web', '{"screen": "/"}'
            FROM generate_series(1, 60000) n"""),
            {"who": who, "at": at},
        )
    await visit_crud.rebuild(db, SITE)
    began = time.monotonic()
    await ErasureCoreService(db).erase("ann", None)
    erased = time.monotonic() - began
    began = time.monotonic()
    day = (NOW - timedelta(days=40)).date()
    assert await RetentionCoreService(db).purge_day(SITE, day, NOW) == 60_000
    purged = time.monotonic() - began
    assert await _rows(db, Visit) == [] == await _rows(db, PageView)
    assert erased < 20 and purged < 20, (erased, purged)
