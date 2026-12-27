"""A website's visits and page views: the same rows however its events arrive, and gone when they are."""

import asyncio
import random
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.crud.visit_crud import DID_KEPT, visit_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.schemas.app_schema import AppCreate
from app.services.core.app_core_service import AppCoreService
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.event_core_service import EventCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import last_hours

pytestmark = pytest.mark.db
SITE = "www"
NOW = datetime.now(UTC)


def _app(app_id: str = SITE, kind: AppKind = AppKind.WEB) -> App:
    return App(
        id=uuid4(),
        public_id=f"public-{app_id}",
        project_id=str(random.randrange(10**15, 10**16)),
        app_id=app_id,
        name=app_id,
        kind=kind,
        allowed_hosts=["www.example.com"] if kind == AppKind.WEB else None,
    )


def _sent(
    name: str = "screen_viewed",
    visitor: str = "ann",
    visit: str = "visit-1",
    ago: int = 60,
    user: str | None = None,
    **properties: str,
) -> dict[str, Any]:
    return {
        "id": uuid4().hex,
        "name": name,
        "timestamp": (NOW - timedelta(seconds=ago)).isoformat(),
        "session_id": visit,
        "user_id": user,
        "metadata": {"device_id": visitor, "screen": "/", **properties},
    }


async def _ingest(db: AsyncSession, *events: dict[str, Any], app: str = SITE) -> None:
    await EventCoreService(db).ingest(app, {"events": list(events)}, "198.51.100.1")


async def _rows(db: AsyncSession, table: type[PageView | Visit]) -> list[Any]:
    columns = table.__table__.c
    result = await db.execute(select(*columns).order_by(*list(columns)[:2]))
    return [tuple(row) for row in result.all()]


def _random_events(rng: random.Random, count: int) -> list[dict[str, Any]]:
    """Events of few visitors, visits and views, so that they meet: ties in time, views without a
    departure and departures without a view, ids and labels missing, blank or not numbers."""
    names = [
        "screen_viewed",
        "screen_viewed",
        "page_left",
        "page_left",
        "link_clicked",
        "action_performed",
        "rage_clicked",
        "script_failed",
    ]
    rows = []
    for _ in range(count):
        properties: dict[str, str] = {}
        choices: dict[str, list[str | None]] = {
            "screen": ["/", "/", "/a", "/b", "", "\u200b"],
            "view_id": [None, "", "v1", "v2", "v3", "v4"],
            "visitor_not_kept": [None, None, None, None, "true"],
            "referrer_host": [None, "a.example", " a.example ", "\u200b"],
            "country": [None, "DE", "FR"],
            "status": [None, "200", "404", "9999999999999"],
            "visible_ms": [None, "0", "1500", "NaN"],
            "scroll_pct": [None, "10", "90"],
            "lcp_ms": [None, "100", "2500.5", "x"],
            "label": [None, "Signed up", " Signed up ", "\u200b", *map(str, range(90))],
            "link_host": [None, "apps.example"],
        }
        for key, values in choices.items():
            value = rng.choice(values)
            if value is not None:
                properties[key] = value
        rows.append(
            {
                "id": UUID(int=rng.getrandbits(128)),
                "app_id": SITE,
                "name": rng.choice(names),
                "timestamp": NOW - timedelta(seconds=rng.randrange(12)),
                "received_at": NOW - timedelta(minutes=rng.randrange(5)),
                "session_id": rng.choice(["s1", "s2", "s3", "", None]),
                "device_id": rng.choice(["d1", "d2", "", None]),
                "device_type": rng.choice(["Desktop", "Mobile", None]),
                "properties": properties,
            }
        )
    return rows


# ── however they arrive ──


@pytest.mark.parametrize("seed", range(8))
async def test_any_order_and_any_batches_make_the_same_rows(
    db: AsyncSession, seed: int
) -> None:
    rng = random.Random(seed)
    events = _random_events(rng, 120)
    await db.execute(insert(Event), events)
    ids = [event["id"] for event in events]
    rng.shuffle(ids)
    while ids:
        size = rng.choice([1, 1, 2, 7, 30])
        batch, ids = ids[:size], ids[size:]
        await visit_crud.merge(db, SITE, batch)
    merged = [await _rows(db, table) for table in (PageView, Visit)]

    await visit_crud.rebuild(db, SITE)

    assert merged[0] and merged[1]
    assert merged == [await _rows(db, table) for table in (PageView, Visit)]


async def test_a_visit_names_the_first_things_done_whatever_came_first(
    db: AsyncSession,
) -> None:
    db.add(_app())
    await db.flush()
    names = [f"{number:03}" for number in range(DID_KEPT + 20)]
    random.Random(1).shuffle(names)
    await _ingest(db, _sent())
    for start in range(0, len(names), 30):
        await _ingest(
            db,
            *(_sent("action_performed", label=n) for n in names[start : start + 30]),
            _sent("action_performed", label=names[0], visitor_not_kept="true"),
        )
    [visit] = (await db.execute(select(Visit))).scalars().all()
    assert visit.did == [f"Action: {name}" for name in sorted(names)[:DID_KEPT]]
    assert visit.actions == len(names)


async def test_a_visit_says_how_it_began_and_ended_and_what_was_done(
    db: AsyncSession,
) -> None:
    db.add(_app())
    await db.flush()
    # The action arrives first, then the last page, then the first.
    await _ingest(db, _sent("link_clicked", ago=20, link_host="b.example"))
    [early] = (await db.execute(select(Visit))).scalars().all()
    assert (early.page_views, early.actions, early.entry) == (0, 1, None)
    assert (await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))).visits == 0

    await _ingest(db, _sent(ago=10, screen="/last", country="FR", view_id="two"))
    await _ingest(
        db,
        _sent(ago=50, screen="/first", country="DE", referrer_host="a.example"),
        _sent("page_left", ago=5, screen="/last", view_id="two", visible_ms="4000"),
        _sent("script_failed", ago=1, screen="/last"),
    )
    db.expire_all()

    [visit] = (await db.execute(select(Visit))).scalars().all()
    assert (visit.entry, visit.exit) == ("/first", "/last")
    assert (visit.country, visit.referrer_host) == ("DE", "a.example")
    assert (visit.page_views, visit.actions, visit.visible_ms) == (2, 1, 4000)
    [last] = (
        (await db.execute(select(PageView).where(PageView.path == "/last")))
        .scalars()
        .all()
    )
    assert (last.views, last.visible_ms) == (1, 4000)


async def test_an_event_sent_twice_is_counted_once(db: AsyncSession) -> None:
    db.add(_app())
    await db.flush()
    view, leave = _sent(view_id="v"), _sent("page_left", view_id="v", visible_ms="5")
    await _ingest(db, view, leave)
    before = [await _rows(db, table) for table in (PageView, Visit)]
    await _ingest(db, view, leave, view)
    assert [await _rows(db, table) for table in (PageView, Visit)] == before


async def test_only_a_website_has_rows(db: AsyncSession) -> None:
    db.add_all([_app("phone", AppKind.MOBILE), _app()])
    await db.flush()
    await _ingest(db, _sent(), app="phone")
    await _ingest(db, _sent(), app="no-such-app")
    assert await _rows(db, Visit) == [] == await _rows(db, PageView)
    await _ingest(db, _sent())
    assert len(await _rows(db, Visit)) == 1


async def test_a_website_registered_after_its_events_has_their_visits(
    db: AsyncSession,
) -> None:
    await _ingest(db, _sent())
    assert await _rows(db, Visit) == []
    created = await AppCoreService(db).create_app(
        AppCreate(
            app_id=SITE,
            name="Site",
            kind=AppKind.WEB,
            allowed_hosts=["www.example.com"],
        )
    )
    assert created is not None
    assert len(await _rows(db, Visit)) == 1


async def test_the_rebuild_command_writes_every_websites_rows(
    real_commits: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.db.database import AsyncSessionLocal
    from app.scripts.rebuild_visits import main

    async with AsyncSessionLocal() as db:
        await _ingest(db, _sent())
        await _ingest(db, _sent(), app="phone")
        db.add_all([_app(), _app("phone", AppKind.MOBILE)])
        await db.commit()

    assert [await main(), await main()] == [0, 0]

    assert capsys.readouterr().out == "www: rebuilt\n" * 2
    async with AsyncSessionLocal() as db:
        assert (await db.scalars(select(Visit.app_id))).all() == [SITE]


async def test_posts_and_rebuilds_at_once_lose_and_double_nothing(
    real_commits: None,
) -> None:
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.commit()

    async def post(turn: int) -> None:
        views = [
            _sent(visit=f"s{n}", view_id=f"v{turn}-{n}", ago=turn) for n in range(5)
        ]
        async with AsyncSessionLocal() as db:
            await _ingest(db, *(views if turn % 2 else views[::-1]))
            await db.commit()

    async def rebuild() -> None:
        async with AsyncSessionLocal() as db:
            await visit_crud.rebuild(db, SITE)
            await db.commit()

    await asyncio.gather(
        *(rebuild() if turn % 5 == 0 else post(turn) for turn in range(20))
    )

    async with AsyncSessionLocal() as db:
        found = [await _rows(db, table) for table in (PageView, Visit)]
        views = await db.scalar(select(func.sum(Visit.page_views)))
        events = await db.scalar(select(func.count()).select_from(Event))
        await visit_crud.rebuild(db, SITE)
        assert found == [await _rows(db, table) for table in (PageView, Visit)]
    assert views == events == 80


async def test_a_repeated_view_id_adds_nothing_to_another_visitors_page_view(
    db: AsyncSession,
) -> None:
    db.add(_app())
    await db.flush()
    await _ingest(db, _sent(view_id="seen"))
    await _ingest(
        db,
        _sent("page_left", "eve", "visit-2", view_id="seen", visible_ms="9000"),
        _sent("page_left", "eve", "visit-1", view_id="seen", visible_ms="9000"),
    )
    [ann] = (
        await db.scalars(select(PageView).where(PageView.visitor_id == "ann"))
    ).all()
    assert (ann.views, ann.visible_ms) == (1, None)


# ── gone with their events ──


async def test_retention_takes_the_rows_that_began_by_the_day_it_deletes(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add(_app())
    events = [
        {**event, "session_id": visit, "device_id": visit, "received_at": at}
        for visit, at in (("old", NOW - timedelta(days=40)), ("new", NOW))
        for event in _random_events(random.Random(1), 1)
    ]
    for number, event in enumerate(events):
        event.update(
            id=UUID(int=number + 1),
            name="screen_viewed",
            properties={"screen": "/"},
        )
    await db.execute(insert(Event), events)
    await visit_crud.rebuild(db, SITE)
    assert len(await _rows(db, Visit)) == 2

    await RetentionCoreService(db).purge_day(
        SITE, (NOW - timedelta(days=40)).date(), NOW
    )

    assert (await db.scalars(select(Visit.session_id))).all() == ["new"]
    assert (await db.scalars(select(PageView.session_id))).all() == ["new"]


@pytest.mark.parametrize("person", ["ann", "ann@example.com"], ids=["visitor", "user"])
@pytest.mark.parametrize("app", [SITE, None], ids=["one app", "all apps"])
async def test_erasing_a_person_erases_their_visits_and_no_one_elses(
    db: AsyncSession, person: str, app: str | None
) -> None:
    db.add_all([_app(), _app("other")])
    await db.flush()
    for site in (SITE, "other"):
        await _ingest(
            db,
            _sent(user="ann@example.com"),
            _sent("page_left", view_id="x", visible_ms="5"),
            _sent(visitor="bob", visit="visit-2"),
            app=site,
        )

    await ErasureCoreService(db).erase(person, app)

    for table in (Visit, PageView):
        left = await db.execute(select(table.app_id, table.visitor_id).distinct())
        assert {tuple(row) for row in left} == {(SITE, "bob"), ("other", "bob")} | (
            {("other", "ann")} if app else set()
        )
