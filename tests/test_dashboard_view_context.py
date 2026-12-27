"""The dashboard view computes what its templates render (luxarch --playbook template-logic).

The page smoke test proves each partial renders; these prove the values the view hands it.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.query_params import WebQuery
from app.main import app
from app.services.views.dashboard_view_service import DashboardViewService


def _view(db: AsyncSession) -> DashboardViewService:
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    return DashboardViewService(db, request)


@pytest.mark.db
async def test_event_types_pie_is_labelled_and_counted(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    ctx = await _view(db).event_types_context("test_app", 24)
    assert ctx["event_types_chart_config"]["series"][0]["data"] == ctx["pie_data"]
    pie = {slice_["name"]: slice_["value"] for slice_ in ctx["pie_data"]}
    assert pie == {
        "Screen View": 1,
        "Button Tapped": 1,
        "Error Occurred": 1,
        "Performance Measured": 1,
    }


@pytest.mark.db
async def test_timeline_series_line_up(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    ctx = await _view(db).timeline_context("test_app", 24)
    (dataset,) = ctx["timeline_chart_config"]["data"]["datasets"]
    labels = ctx["timeline_chart_config"]["data"]["labels"]
    assert dataset["data"] == ctx["timeline_counts"]
    assert len(labels) == len(ctx["timeline_counts"]) > 0
    assert sum(ctx["timeline_counts"]) == len(sample_events)


@pytest.mark.db
async def test_top_screens_bar_runs_least_busy_first(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    ctx = await _view(db).top_screens_context("test_app", 24)
    config = ctx["top_screens_chart_config"]
    labels = config["yAxis"]["data"]
    assert config["series"][0]["data"] == ctx["bar_data"]
    assert len(labels) == len(ctx["bar_data"]) > 0
    assert ctx["bar_data"] == sorted(ctx["bar_data"])
    assert "Home" in labels  # friendly_name applied in the view


@pytest.mark.db
async def test_devices_ratios_are_computed_in_the_view(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    ctx = await _view(db).devices_context("test_app", 24)
    devices, events = ctx["unique_devices"], ctx["total_events"]
    assert ctx["events_per_device"] == (round(events / devices, 1) if devices else 0)
    assert 0 <= ctx["testflight_pct"] <= 100


@pytest.mark.db
async def test_error_series_and_bounds(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    from app.services.core.analytics_core_service import (
        ERROR_TOP_MESSAGES,
        ERROR_TOP_SCREENS,
    )

    ctx = await _view(db).errors_context("test_app", 24)
    chart = ctx["error_timeline_chart_config"]["data"]
    counts = chart["datasets"][0]["data"]
    assert sum(counts) >= 1  # the seeded error_occurred
    assert len(chart["labels"]) == len(counts)
    for error in ctx["error_types"]:
        assert len(error["top_screens"]) <= ERROR_TOP_SCREENS
        assert len(error["top_messages"]) <= ERROR_TOP_MESSAGES


@pytest.mark.db
async def test_explorer_rows_carry_share_examples_and_links(
    db: AsyncSession, sample_events: list[dict[str, object]]
) -> None:
    from app.services.views.dashboard_view_service import KEY_EXAMPLES_SHOWN

    ctx = await _view(db).explorer_context("test_app", 24, None)
    rows = {row["key"]: row for row in ctx["key_rows"]}
    assert "screen" in rows
    screen = rows["screen"]
    assert screen["pct"] == round(screen["count"] / ctx["total_events"] * 100, 1)
    assert len(screen["examples"]) <= KEY_EXAMPLES_SHOWN
    assert screen["url"].startswith("/dashboard/explorer/key/screen")
    for pattern in ctx["patterns"]:
        assert all(k["url"] for k in pattern["keys"])


@pytest.mark.db
async def test_journey_flows_strength_and_all_time_rate(db: AsyncSession) -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import insert

    from app.models.event_model import Event

    now = datetime.now(UTC)
    taps = [("home", "start")] * 4 + [("settings", "save")] * 2
    await db.execute(
        insert(Event),
        [
            {
                "id": uuid4(),
                "app_id": "test_app",
                "name": "button_tapped",
                "timestamp": now,
                "received_at": now,
                "session_id": "s1",
                "properties": {"screen": screen, "button": button},
            }
            for screen, button in taps
        ],
    )

    ctx = await _view(db).journey_context("test_app", WebQuery(hours=0))

    flows = [
        (f["screen"], f["button"], f["count"], f["strength"]) for f in ctx["flow_rows"]
    ]
    assert flows == [("home", "start", 4, 100.0), ("settings", "save", 2, 50.0)]
    assert ctx["interactions_per_hour"] is None  # "All": no per-hour rate
