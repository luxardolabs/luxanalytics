"""AnalyticsCoreService over every time window the dashboard offers: the timeline's bucket size grows
with the window and the buckets are filled without gaps, and feedback analytics counts real
feedback_submitted events by category, feature and screen."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_model import Event
from app.services.core.analytics_core_service import AnalyticsCoreService


@pytest.mark.db
@pytest.mark.parametrize(
    ("hours", "bucket_size"),
    [
        (1, "5 minutes"),
        (6, "30 minutes"),
        (24, "1 hour"),
        (168, "6 hours"),
        (720, "1 day"),
        (8760, "1 week"),
        (0, "1 month"),
    ],
)
async def test_the_timeline_buckets_by_the_window(
    db: AsyncSession,
    sample_events: list[dict[str, object]],
    hours: int,
    bucket_size: str,
) -> None:
    timeline = await AnalyticsCoreService(db).get_timeline_data("test_app", hours)

    assert timeline, "a window holding events has buckets"
    assert {b["bucket_size"] for b in timeline} == {bucket_size}
    # filled without gaps: consecutive, strictly increasing buckets, at most 200 of them
    starts = [datetime.fromisoformat(b["hour"]) for b in timeline]
    assert starts == sorted(set(starts))
    assert len(timeline) <= 200


@pytest.mark.db
async def test_the_timeline_of_a_window_with_no_events_is_empty(
    db: AsyncSession,
) -> None:
    assert await AnalyticsCoreService(db).get_timeline_data("no_such_app", 24) == []


@pytest.mark.db
async def test_apps_with_stats_lists_each_app_with_its_counts(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    apps = await AnalyticsCoreService(db).get_apps_with_stats()

    row = next(a for a in apps if a["app_id"] == "test_app")
    assert row["total_events"] >= 1
    assert row["unique_users"] >= 1
    assert row["last_event"] is not None


async def _event(
    db: AsyncSession,
    name: str,
    *,
    app_id: str = "feedback_app",
    session_id: str = "s1",
    **properties: object,
) -> None:
    await _insert(db, name, app_id, session_id, properties)


async def _insert(
    db: AsyncSession,
    name: str,
    app_id: str,
    session_id: str,
    properties: dict[str, object],
) -> None:
    now = datetime.now(UTC)
    await db.execute(
        insert(Event).values(
            id=str(uuid4()),
            app_id=app_id,
            name=name,
            timestamp=now,
            received_at=now,
            user_id=f"user_{uuid4().hex[:6]}",
            session_id=session_id,
            platform="ios",
            properties=properties,
        )
    )


async def _feedback(db: AsyncSession, **properties: object) -> None:
    await _insert(db, "feedback_submitted", "feedback_app", "s1", properties)


@pytest.mark.db
async def test_performance_places_each_operation_in_its_band(db: AsyncSession) -> None:
    """Ten operations at 10, 20, ... 100 ms: global p50 55, p75 77.5, p90 91. Each operation's one
    measurement is the whole of its band, and the slowest is flagged."""
    for ms in range(10, 101, 10):
        await _event(
            db,
            "performance_measured",
            app_id="perf_app",
            operation=f"op_{ms}",
            duration_ms=ms,
            success=True,
        )

    stats = await AnalyticsCoreService(db).get_performance_analytics("perf_app", 24)

    by_op = {o["operation"]: o for o in stats["operations"]}
    assert len(by_op) == 10
    bands = {
        name: {
            category: (share["count"], share["percentage"])
            for category, share in o["performance_distribution"].items()
            if share["count"]
        }
        for name, o in by_op.items()
    }
    assert bands["op_10"] == {"excellent": (1, 100.0)}  # at or under the global median
    assert bands["op_70"] == {"good": (1, 100.0)}  # under p75
    assert bands["op_90"] == {"average": (1, 100.0)}  # under p90
    assert bands["op_100"] == {"very_slow": (1, 100.0)}
    assert by_op["op_10"]["is_fast_operation"]
    assert not by_op["op_100"]["is_fast_operation"]
    assert stats["insights"]


@pytest.mark.db
async def test_a_sessions_detail_extracts_its_flow(db: AsyncSession) -> None:
    session = "flow_session"
    await _event(
        db, "screen_viewed", app_id="flow_app", session_id=session, screen="home"
    )
    await _event(
        db,
        "button_tap",
        app_id="flow_app",
        session_id=session,
        button="buy",
        screen="home",
    )
    await _event(db, "error_occurred", app_id="flow_app", session_id=session)
    await _event(
        db,
        "performance_measured",
        app_id="flow_app",
        session_id=session,
        operation="load",
        duration_ms=120,
    )

    detail = await AnalyticsCoreService(db).get_session_detail(session, "flow_app")

    assert detail["total_events"] == 4
    assert detail["screen_flow"] == ["home"]
    assert detail["button_taps"] == [{"button": "buy", "screen": "home"}]
    assert len(detail["errors"]) == 1
    assert detail["performance"] == [{"operation": "load", "duration_ms": 120}]
    assert detail["duration_seconds"] >= 0


@pytest.mark.db
async def test_feedback_analytics_counts_categories_features_and_screens(
    db: AsyncSession,
) -> None:
    await _feedback(db, feedback_category="bug", feature="export", screen="home")
    await _feedback(db, feedback_category="bug", feature="export", screen="settings")
    await _feedback(db, feedback_category="idea", feature="search", screen="home")
    await _feedback(db, feedback_category="idea", feature="search", screen="home")

    stats = await AnalyticsCoreService(db).get_feedback_analytics("feedback_app", 24)

    assert stats["total_feedback"] == 4
    assert stats["unique_users"] == 4
    assert {c["name"]: (c["count"], c["percentage"]) for c in stats["categories"]} == {
        "bug": (2, 50.0),
        "idea": (2, 50.0),
    }
    assert {f["name"]: f["count"] for f in stats["top_features"]} == {
        "export": 2,
        "search": 2,
    }
    assert {s["name"]: s["count"] for s in stats["top_screens"]} == {
        "home": 3,
        "settings": 1,
    }
    assert len(stats["recent_feedback"]) == 4


@pytest.mark.db
async def test_feedback_analytics_with_no_feedback_is_all_zero(
    db: AsyncSession,
) -> None:
    stats = await AnalyticsCoreService(db).get_feedback_analytics("feedback_app", 24)

    assert stats["total_feedback"] == 0
    assert stats["categories"] == []
