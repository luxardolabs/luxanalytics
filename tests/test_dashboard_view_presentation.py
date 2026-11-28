"""Presentation the view decides and the templates only print (fw.no_template_logic): the insight
variants, the performance category classes, the profile's days active and the chart configs."""

from datetime import UTC, datetime
from typing import Any

import pytest
from starlette.requests import Request

from app.main import app
from app.services.views.dashboard_view_service import (
    CATEGORY_BAR_CLASSES,
    CATEGORY_CARD_CLASSES,
    DashboardViewService,
    distribution_rows,
    transition_heatmap_config,
)


class _Core:
    """The analytics core, answering each named method with canned data."""

    def __init__(self, **answers: Any) -> None:
        self._answers = answers

    def __getattr__(self, name: str) -> Any:
        async def answer(*args: object, **kwargs: object) -> Any:
            return self._answers[name]

        return answer


@pytest.fixture
def view_with(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A DashboardViewService whose core answers with the given data; no database is touched."""

    def build(**answers: Any) -> DashboardViewService:
        request = Request(
            {"type": "http", "app": app, "headers": [], "query_string": b""}
        )
        view = DashboardViewService.__new__(DashboardViewService)
        monkeypatch.setattr(view, "_request", request, raising=False)
        monkeypatch.setattr(view, "_core", _Core(**answers), raising=False)
        return view

    return build


def _dist(**percentages: float) -> dict[str, dict[str, float]]:
    return {
        c: {"count": 1 if p else 0, "percentage": p} for c, p in percentages.items()
    }


async def test_performance_rows_carry_their_classes_and_skip_empty_categories(
    view_with: Any,
) -> None:
    operation = {
        "operation": "load_feed",
        "performance_distribution": _dist(
            excellent=0, good=20.0, average=50.0, slow=30.0, very_slow=0
        ),
    }
    view = view_with(
        get_performance_analytics={
            "operations": [operation],
            "performance_summary": {
                "performance_thresholds": {"excellent": "≤ 10ms", "mystery": "?"}
            },
            "total_measurements": 3,
            "insights": [
                {"type": "positive", "title": "t", "description": "d"},
                {"type": "attention", "title": "t", "description": "d"},
                {"type": "unknown", "title": "t", "description": "d"},
            ],
        }
    )

    ctx = await view.performance_context("app", 24)

    rows = ctx["operations"][0]["distribution_rows"]
    assert [r["category"] for r in rows] == ["good", "average", "slow"]
    assert rows[0]["bar_class"] == CATEGORY_BAR_CLASSES["good"]
    assert ctx["threshold_cards"] == [
        {
            "category": "excellent",
            "threshold": "≤ 10ms",
            "classes": CATEGORY_CARD_CLASSES["excellent"],
        },
        {"category": "mystery", "threshold": "?", "classes": ""},
    ]
    assert [i["variant"] for i in ctx["insights"]] == ["brand", "danger", "brand"]


async def test_performance_with_no_measurements_has_no_threshold_cards(
    view_with: Any,
) -> None:
    view = view_with(
        get_performance_analytics={
            "operations": [],
            "performance_summary": {},
            "total_measurements": 0,
            "insights": [],
        }
    )

    ctx = await view.performance_context("app", 24)

    assert ctx["threshold_cards"] == []
    assert ctx["operations"] == []


def test_an_unknown_category_bar_falls_back_to_the_surface() -> None:
    rows = distribution_rows({"odd": {"count": 2, "percentage": 10.0}})

    assert rows == [
        {
            "category": "odd",
            "count": 2,
            "percentage": 10.0,
            "bar_class": "bg-surface-20",
            "dot_class": "",
        }
    ]


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (
            datetime(2026, 11, 1, 9, tzinfo=UTC),
            datetime(2026, 11, 1, 18, tzinfo=UTC),
            1,
        ),
        (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 3, tzinfo=UTC), 3),
        (None, datetime(2026, 11, 3, tzinfo=UTC), None),
    ],
)
async def test_days_active_counts_both_ends(
    view_with: Any, first: datetime | None, last: datetime | None, expected: int | None
) -> None:
    view = view_with(
        get_user_profile={
            "user_id": "u1",
            "first_seen": first,
            "last_seen": last,
            "sessions": [],
        }
    )

    ctx = await view.user_profile_context("u1", "app")

    assert ctx["days_active"] == expected


def test_the_heatmap_scales_to_its_busiest_cell() -> None:
    config = transition_heatmap_config(["a", "b"], [[0, 1, 4], [1, 0, 9]], 9)

    assert config["visualMap"]["max"] == 9
    assert config["xAxis"]["data"] == config["yAxis"]["data"] == ["a", "b"]
    assert config["xAxis"]["axisLabel"]["rotate"] == 45
    assert "rotate" not in config["yAxis"]["axisLabel"]
    assert config["series"][0]["data"] == [[0, 1, 4], [1, 0, 9]]
