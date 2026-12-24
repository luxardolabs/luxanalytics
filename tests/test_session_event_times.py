"""What happened inside a session is ordered and measured by the events' own times. A batch arrives at
once, and its rows are inserted in client-id order, which says nothing about when each happened."""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.event_crud import event_crud
from app.models.event_model import Event
from app.services.core.analytics_core_service import AnalyticsCoreService

pytestmark = pytest.mark.db

APP = "batched_app"
START = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=30)
WALK = ["home", "list", "detail", "cart"]


async def _batch(
    db: AsyncSession, events: list[tuple[int, str, str]], session_id: str = "s1"
) -> None:
    """(seconds after START, event name, screen), received together, inserted last event first."""
    received = datetime.now(UTC)
    for seconds, name, screen in reversed(events):
        await db.execute(
            insert(Event).values(
                id=uuid4(),
                app_id=APP,
                name=name,
                timestamp=START + timedelta(seconds=seconds),
                received_at=received,
                session_id=session_id,
                user_id="u1",
                platform="ios",
                properties={"screen": screen} if screen else None,
            )
        )


@pytest.fixture
async def walk(db: AsyncSession) -> None:
    screens = [(20 * i, "screen_viewed", s) for i, s in enumerate(WALK)]
    await _batch(db, [*screens, (70, "app_entered_background", "")])


async def test_the_session_panel_follows_the_events_own_times(
    db: AsyncSession, walk: None
) -> None:
    detail = await AnalyticsCoreService(db).get_session_detail("s1", APP)

    assert detail["screen_flow"] == WALK
    assert detail["duration_seconds"] == 70
    assert detail["first_event"] == START


async def test_the_journey_follows_the_events_own_times(
    db: AsyncSession, walk: None
) -> None:
    journey = await AnalyticsCoreService(db).get_user_journey_analytics(APP, 24)

    assert journey["entry_points"] == [("home", 1)]
    assert {(a, b) for a, b, _ in journey["transitions"]} == {
        ("home", "list"),
        ("list", "detail"),
        ("detail", "cart"),
    }
    assert {d["screen"]: d["avg_seconds"] for d in journey["dwell_times"]} == {
        "home": 20.0,
        "list": 20.0,
        "detail": 20.0,
    }
    assert journey["exit_screens"] == [("cart", 1)]
    assert journey["session_metrics"]["avg_duration_seconds"] == 70


async def test_the_profile_measures_the_session_by_its_events(
    db: AsyncSession, walk: None
) -> None:
    profile = await AnalyticsCoreService(db).get_user_profile("u1", APP)

    assert [s["duration_seconds"] for s in profile["sessions"]] == [70]


async def test_the_events_list_pages_through_a_batch_without_repeat_or_loss(
    db: AsyncSession,
) -> None:
    """Every page is a query of its own, so ties in the order may fall differently on each."""
    await _batch(db, [(i % 3, "tick", "") for i in range(45)])

    ids = []
    for skip in range(0, 45, 10):
        page, total = await event_crud.get_filtered(db, skip=skip, limit=10, app_id=APP)
        assert total == 45
        ids += [(e.timestamp, e.id) for e in page]

    assert ids == sorted(set(ids), reverse=True)
    assert len(ids) == 45


async def test_a_clock_set_back_mid_session_is_left_out_of_the_averages(
    db: AsyncSession,
) -> None:
    """One session that seems to last 25 years beside ten of a minute."""
    long_ago = -int((START - datetime(2001, 1, 1, tzinfo=UTC)).total_seconds())
    for number in range(11):
        first = long_ago if number == 0 else 0
        await _batch(
            db,
            [(first, "screen_viewed", "home"), (60, "screen_viewed", "list")],
            session_id=f"s{number}",
        )

    metrics = await event_crud.get_session_metrics(db, 24, APP)

    assert metrics["total_sessions"] == 11
    assert metrics["avg_duration_seconds"] == 60
    assert metrics["median_duration_seconds"] == 60


async def test_each_backgrounding_takes_the_last_screen_within_five_minutes(
    db: AsyncSession,
) -> None:
    await _batch(
        db,
        [
            (0, "screen_viewed", "home"),
            (10, "app_entered_background", ""),
            (20, "screen_viewed", "list"),
            (25, "app_entered_background", ""),
            (30, "app_entered_background", ""),
            (400, "app_entered_background", ""),
        ],
    )
    await _batch(db, [(5, "app_entered_background", "")], session_id="s2")

    exits = dict(await event_crud.get_exit_screens(db, 24, APP))

    assert exits == {"home": 1, "list": 2}


async def test_the_exit_screens_cost_follows_the_events_not_their_square(
    db: AsyncSession,
) -> None:
    """One client may keep sending one session and one moment."""
    now = datetime.now(UTC)
    await db.execute(
        insert(Event),
        [
            {
                "id": uuid4(),
                "app_id": APP,
                "name": name,
                "timestamp": START,
                "received_at": now - timedelta(seconds=10 * i + 5 * after_view),
                "session_id": "s1",
                "platform": "ios",
                "properties": {"screen": "home"},
            }
            for i in range(4000)
            for after_view, name in enumerate(
                ("app_entered_background", "screen_viewed")
            )
        ],
    )

    started = time.perf_counter()
    exits = await event_crud.get_exit_screens(db, 24, APP)
    spent = time.perf_counter() - started

    assert exits == [("home", 4000)]
    assert spent < 1
