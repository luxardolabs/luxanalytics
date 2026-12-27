"""What the dashboard's figures say against the events they are made from."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeline import bucket_start, next_bucket
from app.crud.event_crud import DWELL_SCREENS_SHOWN, OPERATIONS_SHOWN
from app.models.event_model import Event
from app.services.core.analytics_core_service import AnalyticsCoreService

APP = "figures_app"


async def _store(
    db: AsyncSession,
    name: str,
    *,
    ago: timedelta = timedelta(minutes=5),
    at: datetime | None = None,
    user_id: str | None = None,
    device_id: str | None = None,
    **properties: str,
) -> None:
    moment = at or datetime.now(UTC) - ago
    await db.execute(
        insert(Event).values(
            id=uuid4(),
            app_id=APP,
            name=name,
            timestamp=moment,
            received_at=moment,
            user_id=user_id,
            device_id=device_id,
            platform="ios",
            properties=properties or None,
        )
    )


# ── The timeline ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.db
@pytest.mark.parametrize("hours", [1, 6, 24, 168, 720, 2160, 2184, 8760, 0])
async def test_the_timeline_counts_every_event_of_its_window(
    db: AsyncSession, hours: int
) -> None:
    """2160 and 2184 start on different weekdays, so at most one starts on a Monday."""
    window = hours or 8760 * 3
    for share in (0.02, 0.4, 0.7, 0.98):
        await _store(db, "tick", ago=timedelta(hours=window * share))

    timeline = await AnalyticsCoreService(db).get_timeline_data(APP, hours)

    assert sum(point["count"] for point in timeline) == 4


@pytest.mark.parametrize(
    ("key", "start", "following"),
    [
        ("5min", "2026-12-31T23:55", "2027-01-01T00:00"),
        ("30min", "2026-12-31T23:30", "2027-01-01T00:00"),
        ("1hour", "2026-12-31T23:00", "2027-01-01T00:00"),
        ("6hour", "2026-12-31T18:00", "2027-01-01T00:00"),
        ("1day", "2026-12-31T00:00", "2027-01-01T00:00"),
        ("1week", "2026-12-28T00:00", "2027-01-04T00:00"),
        ("1month", "2026-12-01T00:00", "2027-01-01T00:00"),
    ],
)
def test_a_bucket_starts_where_the_query_cuts_it(
    key: str, start: str, following: str
) -> None:
    moment = datetime(2026, 12, 31, 23, 59, 58, 999, tzinfo=UTC)
    first = bucket_start(key, moment)

    assert first == datetime.fromisoformat(f"{start}+00:00")
    assert next_bucket(key, first) == datetime.fromisoformat(f"{following}+00:00")


# ── Errors ───────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.db
async def test_an_error_without_a_type_is_an_error(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    await _store(db, "error_occurred")
    page = await dashboard_client.get(f"/dashboard/errors/content?app_id={APP}")

    assert "No errors in this period" not in page.text
    assert "carry no error_type" in page.text


@pytest.mark.db
async def test_the_error_total_counts_errors_and_nothing_else(db: AsyncSession) -> None:
    """More types than the list shows, and sign-in attempts, which are not errors."""
    for i in range(30):
        await _store(db, "error_occurred", error_type=f"type_{i}")
    await _store(db, "authentication_attempt", auth_method="face_id")

    stats = await AnalyticsCoreService(db).get_error_analytics(APP, 24)

    assert stats["total_errors"] == 30
    assert stats["auth_attempts"] == [("face_id", 1)]


@pytest.mark.db
async def test_a_sign_in_attempt_is_not_called_a_failure(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    """The event names its method and no outcome."""
    await _store(db, "authentication_attempt", auth_method="face_id")
    page = await dashboard_client.get(f"/dashboard/errors/content?app_id={APP}")

    assert "face_id" in page.text
    assert "Fail" not in page.text and "failed" not in page.text


# ── Performance ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.db
async def test_an_operations_distribution_is_of_its_own_measurements(
    db: AsyncSession,
) -> None:
    for ms in range(1, 101):
        await _store(
            db, "performance_measured", operation="spread", duration_ms=str(ms)
        )
    for _ in range(8):
        await _store(db, "performance_measured", operation="even", duration_ms="10.5")
    await _store(db, "performance_measured", operation="odd", duration_ms="n/a")

    stats = await AnalyticsCoreService(db).get_performance_analytics(APP, 24)
    counts = {
        op["operation"]: {
            k: v["count"] for k, v in op["performance_distribution"].items()
        }
        for op in stats["operations"]
    }

    assert counts["even"]["excellent"] == 8
    assert sum(counts["even"].values()) == 8
    assert sum(counts["spread"].values()) == 100
    assert all(counts["spread"].values())
    assert not any(counts["odd"].values())


# ── Feedback, overview, devices, profile ─────────────────────────────────────────────────────────


@pytest.mark.db
async def test_feedback_figures_come_from_the_feedback(db: AsyncSession) -> None:
    await _store(
        db,
        "feedback_submitted",
        contact_email="a@example.com",
        is_premium="true",
        feedback_length="30",
    )
    await _store(db, "feedback_submitted", feedback_content="ten chars!")
    await _store(db, "feedback_submitted", contact_email="", is_premium="false")

    stats = await AnalyticsCoreService(db).get_feedback_analytics(APP, 24)

    assert (stats["with_email"], stats["email_percentage"]) == (1, 33.3)
    assert (stats["premium_count"], stats["premium_percentage"]) == (1, 33.3)
    assert stats["avg_length"] == 20


@pytest.mark.db
async def test_the_event_types_card_counts_past_the_top_list(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    for i in range(14):
        await _store(db, f"event_{i}")

    assert await AnalyticsCoreService(db).count_event_types(APP, 24) == 14
    page = await dashboard_client.get(f"/dashboard/overview/content?app_id={APP}")
    card = page.text.partition("Event Types")[2][:600]
    assert ">14<" in "".join(card.split())


@pytest.mark.db
async def test_an_empty_device_id_is_no_device(db: AsyncSession) -> None:
    await _store(db, "tick", device_id="")
    await _store(db, "tick", device_id="phone")

    stats = await AnalyticsCoreService(db).get_device_analytics(APP, 24)

    assert stats["unique_devices"] == 1


@pytest.mark.db
async def test_days_active_counts_calendar_days(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    for minutes in (-1, 1):
        await _store(
            db, "tick", at=midnight + timedelta(minutes=minutes), user_id="owl"
        )

    panel = await dashboard_client.get(f"/dashboard/user/owl?app_id={APP}")
    card = "".join(panel.text.partition("Days Active")[2][:400].split())
    assert ">2<" in card


# ── The journey's chart ──────────────────────────────────────────────────────────────────────────


def _has_cycle(links: list[dict[str, str]]) -> bool:
    after: dict[str, set[str]] = {}
    for link in links:
        after.setdefault(link["source"], set()).add(link["target"])
    open_nodes: set[str] = set()
    done: set[str] = set()

    def visit(node: str) -> bool:
        if node in open_nodes:
            return True
        if node in done:
            return False
        open_nodes.add(node)
        found = any(visit(n) for n in after.get(node, ()))
        open_nodes.discard(node)
        done.add(node)
        return found

    return any(visit(node) for node in list(after))


async def _sankey(
    db: AsyncSession, walks: list[list[str]]
) -> dict[str, list[dict[str, str]]]:
    now = datetime.now(UTC) - timedelta(minutes=10)
    for number, walk in enumerate(walks):
        for step, screen in enumerate(walk):
            moment = now + timedelta(seconds=step)
            await db.execute(
                insert(Event).values(
                    id=uuid4(),
                    app_id=APP,
                    name="screen_viewed",
                    timestamp=moment,
                    received_at=moment,
                    session_id=f"s{number}",
                    platform="ios",
                    properties={"screen": screen},
                )
            )
    journey = await AnalyticsCoreService(db).get_user_journey_analytics(APP, 24)
    data: dict[str, list[dict[str, str]]] = journey["sankey_data"]
    return data


@pytest.mark.db
async def test_a_screen_named_like_the_start_node_is_drawn_beside_it(
    db: AsyncSession,
) -> None:
    """ECharts draws no chart whose links hold a cycle."""
    data = await _sankey(db, [["App Start", "home", "App Start"]])

    assert not _has_cycle(data["links"])
    assert [n["name"] for n in data["nodes"]].count("App Start") == 2
    known = {n.get("id", n["name"]) for n in data["nodes"]}
    assert {
        link[end] for link in data["links"] for end in ("source", "target")
    } <= known


@pytest.mark.db
async def test_going_back_and_forth_past_the_listed_entry_screens_is_no_cycle(
    db: AsyncSession,
) -> None:
    """20 entry screens are listed; the walk that starts on another is led to by none of them."""
    busy = [[f"entry_{i}", f"next_{i}"] for i in range(20) for _ in range(2)]
    data = await _sankey(db, [*busy, ["a", "b", "a", "b"]])

    assert not _has_cycle(data["links"])


@pytest.mark.db
async def test_the_sankey_shows_a_nodes_name_not_its_id(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    await _sankey(db, [["home", "list"]])
    page = await dashboard_client.get(f"/dashboard/journey/content?app_id={APP}")

    assert page.status_code == 200
    assert '"formatter": "{b}"' in page.text.replace("&#34;", '"')


@pytest.mark.db
async def test_the_tables_of_client_named_things_show_the_busiest(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    """A client names its own operations and screens."""
    for i in range(OPERATIONS_SHOWN + 5):
        await _store(
            db, "performance_measured", operation=f"op_{i:03d}", duration_ms="1"
        )
    for _ in range(2):
        await _store(db, "performance_measured", operation="busy", duration_ms="1")
    walk = [f"screen_{i:03d}" for i in range(DWELL_SCREENS_SHOWN + 5)]
    await _sankey(db, [walk])

    core = AnalyticsCoreService(db)
    performance = await core.get_performance_analytics(APP, 24)
    journey = await core.get_user_journey_analytics(APP, 24)

    assert len(performance["operations"]) == OPERATIONS_SHOWN
    assert performance["operations"][0]["operation"] == "busy"
    assert performance["operation_count"] == OPERATIONS_SHOWN + 6
    assert all(
        f"of the {OPERATIONS_SHOWN} most measured operations" in insight["title"]
        for insight in performance["insights"]
    )
    assert len(journey["dwell_times"]) == DWELL_SCREENS_SHOWN
    page = await dashboard_client.get(f"/dashboard/performance/content?app_id={APP}")
    assert "most measured of 106 operations" in page.text


@pytest.mark.db
async def test_a_measurement_that_names_no_operation_is_of_an_unknown_one(
    db: AsyncSession,
) -> None:
    await _store(db, "performance_measured", duration_ms="1")
    await _store(db, "performance_measured", duration_ms="2", operation="")

    stats = await AnalyticsCoreService(db).get_performance_analytics(APP, 24)

    assert [o["operation"] for o in stats["operations"]] == ["unknown"]
    assert stats["operation_count"] == 1
    assert stats["insights"][0]["title"] == "1 operations performing excellently"


@pytest.mark.db
@pytest.mark.parametrize("hours", [720, 2160, 0])
async def test_the_timeline_is_cut_in_utc_whatever_the_database_zone(
    db: AsyncSession, hours: int
) -> None:
    for days in range(5):
        await _store(db, "tick", ago=timedelta(days=days, hours=3))
    await db.execute(text("SET LOCAL TIME ZONE 'America/New_York'"))

    timeline = await AnalyticsCoreService(db).get_timeline_data(APP, hours)

    assert sum(point["count"] for point in timeline) == 5
