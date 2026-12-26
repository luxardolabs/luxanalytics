"""The Data page: the retention report, the stored totals and erasing one person's data."""

import logging
import re
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_model import App
from app.models.daily_total_model import DailyTotal
from app.models.device_model import Device
from app.models.event_model import Event

pytestmark = pytest.mark.db

NOW = datetime.now(UTC)


def _event(app_id: str, days_ago: int = 0, **ids: str | None) -> Event:
    at = NOW - timedelta(days=days_ago)
    return Event(app_id=app_id, name="tap", timestamp=at, received_at=at, **ids)


async def _events(db: AsyncSession) -> int:
    return (await db.execute(select(func.count(Event.id)))).scalar_one()


async def _devices(db: AsyncSession) -> set[tuple[str, str]]:
    rows = await db.execute(select(Device.app_id, Device.device_id))
    return {(r.app_id, r.device_id) for r in rows}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/data/"),
        ("GET", "/data/report"),
        ("GET", "/data/totals"),
        ("POST", "/data/person"),
        ("POST", "/data/person/erase"),
    ],
)
async def test_every_route_needs_a_sign_in(
    client: AsyncClient, db: AsyncSession, method: str, path: str
) -> None:
    db.add(_event("a", device_id="d1"))
    await db.flush()
    data = {"person": "d1"} if method == "POST" else None
    r = await client.request(method, path, data=data)
    assert r.status_code in {303, 401}
    assert await _events(db) == 1


async def test_another_sites_page_cannot_erase_anyone(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    db.add(_event("a", device_id="d1"))
    await db.flush()
    r = await dashboard_client.post(
        "/data/person/erase",
        data={"person": "d1"},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    assert await _events(db) == 1


async def test_the_report_tries_a_setting_without_deleting(
    dashboard_client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", None)
    db.add_all([_event("phone", 1), _event("phone", 500)])
    await db.flush()

    assert "Kept for ever" in (await dashboard_client.get("/data/")).text
    now = (await dashboard_client.get("/data/report?days=")).text
    assert "0 events are past their retention" in now
    tried = (await dashboard_client.get("/data/report?days=397")).text
    assert "1 events are past their retention and would be deleted" in tried
    assert await _events(db) == 2


async def test_the_report_names_a_deleted_app_and_what_the_next_pass_deletes(
    dashboard_client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 397)
    gone = App(public_id="p" * 32, project_id="1" * 16, app_id="gone", name="Gone")
    gone.soft_delete()
    empty = App(public_id="q" * 32, project_id="2" * 16, app_id="empty", name="Empty")
    db.add_all([gone, empty, _event("gone", 500)])
    await db.flush()
    page = (await dashboard_client.get("/data/report")).text
    assert "1 events are past their retention; the next daily pass deletes them" in page
    assert re.search(r">\s*Deleted\s*</span>", page)
    assert "—" in page  # Empty holds no event, so it has no oldest


async def test_a_device_record_without_events_is_found_and_erased(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    db.add(Device(app_id="a", device_id="d1"))
    await db.flush()
    form = {"person": "d1"}
    assert (
        "Device record in: a"
        in (await dashboard_client.post("/data/person", data=form)).text
    )
    erased = await dashboard_client.post("/data/person/erase", data=form)
    assert "0 events and 1 device records deleted" in erased.text
    for app_id, where in (("", "id."), ("a", "id in this app.")):
        form["app_id"] = app_id
        again = (await dashboard_client.post("/data/person", data=form)).text
        assert f"Nothing is stored under this {where}" in again


@pytest.mark.parametrize("days", ["29", "-1", "x", "99999999999999999999"])
async def test_a_setting_no_server_takes_is_refused_in_the_report(
    dashboard_client: AsyncClient, days: str
) -> None:
    r = await dashboard_client.get("/data/report", params={"days": days})
    assert (r.status_code, r.headers["HX-Error-Swap"]) == (400, "true")
    assert "from 30 to 36500" in r.text
    # with the server's own report under it: this answer replaced one that may not have come yet
    assert "events are past their retention" in r.text


async def test_the_stored_totals_download(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    db.add(
        DailyTotal(
            app_id="a",
            day=date(2025, 1, 2),
            events=9,
            visitors=3,
            visits=4,
            screens=[{"screen": "/", "views": 5}],
        )
    )
    await db.flush()
    r = await dashboard_client.get("/data/totals")
    assert r.json() == [
        {
            "app_id": "a",
            "day": "2025-01-02",
            "events": 9,
            "visitors": 3,
            "visits": 4,
            "screens": [{"screen": "/", "views": 5}],
        }
    ]


async def test_erasing_a_user_takes_their_events_and_emptied_devices_only(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    db.add_all(
        [
            _event("a", user_id="alice", device_id="own"),
            _event("b", user_id="alice", device_id="own"),
            _event("a", user_id="alice", device_id="shared"),
            _event("a", user_id="bob", device_id="shared"),
            _event("a", user_id="Alice", device_id="other"),
        ]
    )
    for app_id, device_id in (
        ("a", "own"),
        ("b", "own"),
        ("a", "shared"),
        ("a", "other"),
    ):
        db.add(Device(app_id=app_id, device_id=device_id))
    await db.flush()

    found = (await dashboard_client.post("/data/person", data={"person": "alice"})).text
    assert "a: 2 events" in found
    assert "b: 1 events" in found
    assert 'value="shared"' in found
    assert 'value="bob"' not in found
    assert await _events(db) == 5

    erased = await dashboard_client.post("/data/person/erase", data={"person": "alice"})
    assert "3 events and 2 device records deleted" in erased.text
    left = set((await db.execute(select(Event.user_id))).scalars())
    assert left == {"bob", "Alice"}
    assert await _devices(db) == {("a", "shared"), ("a", "other")}


async def test_erasing_a_device_in_one_app_leaves_the_other_app(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    for app_id in ("a", "b"):
        db.add(_event(app_id, device_id="d1", user_id=None))
        db.add(Device(app_id=app_id, device_id="d1"))
    await db.flush()
    form = {"person": "d1", "app_id": "a"}
    r = await dashboard_client.post("/data/person/erase", data=form)
    assert "1 events and 1 device records deleted" in r.text
    assert await _devices(db) == {("b", "d1")}
    assert (await db.execute(select(Event.app_id))).scalars().all() == ["b"]


@pytest.mark.parametrize("path", ["/data/person", "/data/person/erase"])
async def test_an_empty_id_is_refused_and_erases_nothing(
    dashboard_client: AsyncClient, db: AsyncSession, path: str
) -> None:
    db.add_all([_event("a", device_id=""), _event("a", user_id="")])
    await db.flush()
    r = await dashboard_client.post(path, data={"person": ""})
    assert r.status_code == 400
    assert await _events(db) == 2


async def test_an_id_is_shown_as_text(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    hostile = '"><script>alert(1)</script>'
    db.add(_event("a", device_id="d1", user_id=hostile))
    await db.flush()
    for person in ("d1", hostile):
        r = await dashboard_client.post("/data/person", data={"person": person})
        assert "<script>alert" not in r.text
        assert "&lt;script&gt;" in r.text


async def test_the_erased_id_reaches_no_log_line(
    dashboard_client: AsyncClient, db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    db.add(_event("a", device_id="secret-person-id"))
    await db.flush()
    with caplog.at_level(logging.DEBUG):
        for path in ("/data/person", "/data/person/erase"):
            await dashboard_client.post(path, data={"person": "secret-person-id"})
    ours = [r for r in caplog.records if r.name.startswith("app.")]
    assert any(r.getMessage() == "Erased one person's data" for r in ours)
    assert not [r for r in ours if "secret-person-id" in str(r.__dict__)]


async def test_the_erased_id_reaches_no_span(
    span_exporter: InMemorySpanExporter, dashboard_client: AsyncClient
) -> None:
    await dashboard_client.post("/data/person/erase", data={"person": "secret-id"})
    spans = span_exporter.get_finished_spans()
    assert any(s.name == "ErasureCoreService.erase" for s in spans)
    assert "secret-id" not in "".join(s.to_json() for s in spans)


async def _create(client: AsyncClient, days: str) -> int:
    form = {"name": "Phone", "app_id": "phone", "retention_days": days}
    return (await client.post("/apps/", data=form)).status_code


async def _stored(db: AsyncSession) -> int | None:
    query = select(App.retention_days).where(App.app_id == "phone")
    return (await db.execute(query)).scalar_one()


@pytest.mark.parametrize(("typed", "stored"), [("", None), ("0", 0), (" 397 ", 397)])
async def test_an_app_takes_a_retention_of_its_own(
    dashboard_client: AsyncClient, db: AsyncSession, typed: str, stored: int | None
) -> None:
    assert await _create(dashboard_client, typed) == 200
    assert await _stored(db) == stored


@pytest.mark.parametrize("days", ["29", "-5", "soon", "36501"])
async def test_an_unusable_retention_is_refused(
    dashboard_client: AsyncClient, days: str
) -> None:
    assert await _create(dashboard_client, days) == 400


async def test_editing_changes_or_clears_the_retention_and_otherwise_leaves_it(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    await _create(dashboard_client, "90")
    form = {"name": "Phone", "is_active": "on"}
    for sent, stored in (
        ({}, 90),
        ({"retention_days": "0"}, 0),
        ({"retention_days": ""}, None),
    ):
        r = await dashboard_client.put("/apps/phone", data={**form, **sent})
        assert r.status_code == 200
        assert await _stored(db) == stored
