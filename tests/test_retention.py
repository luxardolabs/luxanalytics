"""Events are deleted once past their app's retention, and never before their day's totals are stored
(docs/adrs/001)."""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.jobs.retention_job as job
import app.main as main_module
from app.core.config import Settings, settings
from app.core.retention_days import days_in_force
from app.crud.retention_crud import RetentionCRUD, retention_crud
from app.db.database import get_db_context
from app.models.app_model import App
from app.models.daily_total_model import DailyTotal
from app.models.device_model import Device
from app.models.event_model import Event
from app.services.core.retention_core_service import RetentionCoreService

NOW = datetime(2026, 12, 26, 15, 0, tzinfo=UTC)


def _app(app_id: str, retention_days: int | None = None) -> App:
    return App(
        public_id=uuid4().hex,
        project_id=uuid4().hex[:16],
        app_id=app_id,
        name=app_id,
        retention_days=retention_days,
    )


def _event(app_id: str, received_at: datetime, **fields: object) -> Event:
    return Event(
        app_id=app_id,
        name=fields.pop("name", "tap"),
        timestamp=fields.pop("timestamp", received_at),
        received_at=received_at,
        **fields,
    )


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


async def _count(db: AsyncSession, app_id: str) -> int:
    query = select(func.count(Event.id)).where(Event.app_id == app_id)
    return (await db.execute(query)).scalar_one()


async def _totals(db: AsyncSession, app_id: str) -> list[DailyTotal]:
    query = (
        select(DailyTotal).where(DailyTotal.app_id == app_id).order_by(DailyTotal.day)
    )
    return list((await db.execute(query)).scalars())


@pytest.mark.parametrize(
    ("own", "server", "kept"),
    [
        (None, None, None),
        (None, 397, 397),
        (0, 397, None),
        (0, None, None),
        (30, 397, 30),
        (500, 397, 500),
        (90, None, 90),
    ],
)
def test_an_apps_own_retention_wins_over_the_servers(
    own: int | None, server: int | None, kept: int | None
) -> None:
    assert days_in_force(own, server) == kept


@pytest.mark.parametrize("days", ["0", "-1", "29", "36501", "abc", "39.5"])
def test_the_server_refuses_to_start_on_an_unusable_retention(
    monkeypatch: pytest.MonkeyPatch, days: str
) -> None:
    monkeypatch.setenv("EVENT_RETENTION_DAYS", days)
    with pytest.raises(ValidationError, match="EVENT_RETENTION_DAYS"):
        Settings()


def test_unset_keeps_every_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVENT_RETENTION_DAYS", raising=False)
    assert Settings().EVENT_RETENTION_DAYS is None


@pytest.mark.db
async def test_with_nothing_set_a_pass_deletes_nothing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", None)
    db.add_all([_app("a"), _event("a", _ago(5000)), _event("no_row", _ago(5000))])
    db.add(Device(app_id="a", device_id="d", last_seen=_ago(5000)))
    await db.flush()

    assert await job.run_pass(NOW) == 0

    assert (await _count(db, "a"), await _count(db, "no_row")) == (1, 1)
    assert (await db.execute(select(func.count(Device.device_id)))).scalar_one() == 1
    assert await _totals(db, "a") == []


@pytest.mark.db
async def test_each_app_loses_only_what_is_past_its_own_retention(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 397)
    deleted = _app("deleted")
    deleted.soft_delete()
    db.add_all([_app("server"), _app("keeps", 0), _app("short", 30), deleted])
    for app_id in ("server", "keeps", "short", "deleted", "no_row"):
        db.add_all([_event(app_id, _ago(age)) for age in (1, 29, 32, 396, 399)])
    await db.flush()

    assert await job.run_pass(NOW) == 6

    left = {a: await _count(db, a) for a in ("server", "keeps", "short")}
    assert left == {"server": 4, "keeps": 5, "short": 2}
    # a deleted app and an id no app holds follow the server's setting
    assert (await _count(db, "deleted"), await _count(db, "no_row")) == (4, 4)


@pytest.mark.db
async def test_a_day_is_deleted_whole_by_the_servers_clock(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first kept day is 2026-11-26; the device's own clock decides nothing."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    midnight = datetime(2026, 11, 26, tzinfo=UTC)
    db.add_all(
        [
            _event("a", midnight, timestamp=datetime(2001, 1, 1, tzinfo=UTC)),
            _event("a", midnight - timedelta(microseconds=1), timestamp=NOW),
        ]
    )
    await db.flush()

    assert await job.run_pass(NOW) == 1

    left = (await db.execute(select(Event.received_at))).scalars().all()
    assert left == [midnight]
    assert [t.day for t in await _totals(db, "a")] == [date(2026, 11, 25)]


@pytest.mark.db
async def test_the_totals_count_people_and_name_none_of_them(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    old = _ago(40)
    for visitor in ("v1", "v2", "v3"):
        for _ in range(2):
            db.add(
                _event(
                    "a",
                    old,
                    name="screen_viewed",
                    device_id=visitor,
                    session_id=f"s-{visitor}",
                    user_id=f"u-{visitor}",
                    properties={"screen": "/pricing"},
                )
            )
    # one person's private link, opened often, and an event with empty ids
    for _ in range(9):
        db.add(
            _event(
                "a",
                old,
                name="screen_viewed",
                device_id="v1",
                properties={"screen": "/invite/alice-7f3"},
            )
        )
    db.add(_event("a", old, device_id="", session_id=""))
    await db.flush()

    assert await job.run_pass(NOW) == 16

    [total] = await _totals(db, "a")
    assert (total.events, total.visitors, total.visits) == (16, 3, 3)
    assert total.screens == [{"screen": "/pricing", "views": 6}]


@pytest.mark.db
async def test_a_day_whose_totals_are_not_stored_is_not_deleted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stores_nothing(*_: object) -> None:
        return None

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    monkeypatch.setattr(RetentionCRUD, "store_totals", stores_nothing)
    db.add(_event("a", _ago(40)))
    await db.flush()

    assert await job.run_pass(NOW) == 0
    assert await _count(db, "a") == 1


@pytest.mark.db
async def test_totals_already_stored_are_kept_when_events_of_the_day_come_back(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add_all([_event("a", _ago(40)) for _ in range(5)])
    await db.flush()
    assert await job.run_pass(NOW) == 5

    db.add(_event("a", _ago(40)))
    await db.flush()
    assert await job.run_pass(NOW) == 1

    assert [t.events for t in await _totals(db, "a")] == [5]


@pytest.mark.db
async def test_a_device_goes_with_its_last_events(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add_all([_app("a"), _app("keeps", 0)])
    for app_id in ("a", "keeps"):
        db.add(Device(app_id=app_id, device_id="gone", last_seen=_ago(40)))
        db.add(Device(app_id=app_id, device_id="here", last_seen=_ago(2)))
    await db.flush()

    await job.run_pass(NOW)

    left = await db.execute(
        select(Device.app_id, Device.device_id).order_by(
            Device.app_id, Device.device_id
        )
    )
    assert [tuple(r) for r in left] == [
        ("a", "here"),
        ("keeps", "gone"),
        ("keeps", "here"),
    ]


@pytest.mark.db
async def test_an_app_set_to_keep_everything_during_a_pass_loses_no_more(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    app = _app("a")
    db.add_all([app, _event("a", _ago(40))])
    await db.flush()
    service = RetentionCoreService(db)
    [due] = await service.due_days(NOW)

    app.retention_days = 0
    await db.flush()

    assert await service.purge_day(due.app_id, due.day, NOW) == 0
    assert await _count(db, "a") == 1


@pytest.mark.db
async def test_two_passes_at_once_delete_and_count_a_day_once(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second process finds the lock held and leaves the pass to the first."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    async with get_db_context() as db:
        db.add_all([_event("a", _ago(40)) for _ in range(3)])

    async with get_db_context() as first:
        assert await retention_crud.try_lock(first)
        assert await job.run_pass(NOW) is None
        day = _ago(40).date()
        assert await RetentionCoreService(first).purge_day("a", day, NOW) == 3

    async with get_db_context() as db:
        assert await _count(db, "a") == 0
        assert [t.events for t in await _totals(db, "a")] == [3]


@pytest.mark.db
async def test_the_report_says_what_a_setting_would_delete_and_deletes_nothing(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", None)
    db.add_all([_app("a"), _app("keeps", 0)])
    for app_id in ("a", "keeps", "no_row"):
        db.add_all([_event(app_id, _ago(1)), _event(app_id, _ago(400))])
    await db.flush()

    lines = await RetentionCoreService(db).report(397, NOW)

    assert {(x.app_id, x.days, x.events, x.past_retention) for x in lines} == {
        ("a", 397, 2, 1),
        ("keeps", None, 2, 0),
        ("no_row", 397, 2, 1),
    }
    assert {x.oldest for x in lines} == {_ago(400)}
    assert await _count(db, "a") == 2


async def test_a_failed_pass_is_logged_and_tried_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    passes: list[int] = []
    again = asyncio.Event()

    async def fails_once() -> int:
        passes.append(1)
        if len(passes) == 1:
            raise OSError("database away")
        again.set()
        return 0

    monkeypatch.setattr(job, "run_pass", fails_once)
    monkeypatch.setattr(job, "FIRST_PASS_SECONDS", 0)
    monkeypatch.setattr(job, "RETRY_SECONDS", 0)
    with caplog.at_level(logging.INFO, logger=job.__name__):
        task = job.start_retention()
        await asyncio.wait_for(again.wait(), 5)
        await job.stop_retention(task)

    assert "Retention pass failed" in caplog.text
    assert len(passes) == 2
    assert task.cancelled()


@pytest.mark.parametrize(
    ("days", "line"),
    [(None, "events are kept for ever"), (397, "deleted daily")],
)
async def test_each_start_says_how_long_events_are_kept(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    days: int | None,
    line: str,
) -> None:
    async def nothing(*_: object) -> None:
        return None

    class Engine:
        dispose = staticmethod(nothing)

    monkeypatch.setattr(main_module, "async_engine", Engine)
    monkeypatch.setattr(main_module, "ensure_session_generation", nothing)
    monkeypatch.setattr(main_module, "wait_for_database", nothing)
    monkeypatch.setattr(main_module, "close_redis_client", nothing)
    monkeypatch.setattr(main_module, "shutdown_tracing", lambda **_: None)
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", days)
    with caplog.at_level(logging.INFO, logger=job.__name__):
        async with main_module.lifespan(FastAPI()):
            assert [t for t in asyncio.all_tasks() if t.get_name() == "retention"]
    assert caplog.text.count(line) == 1
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "retention"]
