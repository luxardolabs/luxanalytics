"""Retention, daily totals and erasure under hostile or unlucky input (docs/adrs/001)."""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.jobs.retention_job as job
from app.core.config import settings
from app.db.database import get_db_context
from app.models.event_model import Event
from app.services.core.erasure_core_service import ErasureCoreService

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 26, 15, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=40)


def _event(app_id: str, at: datetime = OLD, **fields: object) -> Event:
    return Event(
        app_id=app_id,
        name=fields.pop("name", "tap"),
        timestamp=at,
        received_at=at,
        **fields,
    )


async def _events(db: AsyncSession, app_id: str) -> int:
    query = select(func.count(Event.id)).where(Event.app_id == app_id)
    return (await db.execute(query)).scalar_one()


@pytest.mark.parametrize("devices", [500, 17_000])
async def test_a_user_id_on_many_devices_can_be_erased(
    dashboard_client: AsyncClient, db: AsyncSession, devices: int
) -> None:
    """500 is the control. A client chooses its device ids and user ids, thousands a minute."""
    await db.execute(
        text(
            "INSERT INTO events (id, app_id, name, timestamp, received_at, user_id, device_id)"
            " SELECT gen_random_uuid(), 'a', 'tap', now(), now(), 'alice', 'd' || n"
            " FROM generate_series(1, :n) n"
        ),
        {"n": devices},
    )
    r = await dashboard_client.post("/data/person/erase", data={"person": "alice"})
    assert r.status_code == 200, r.text[:300]
    assert await _events(db, "a") == 0


@pytest.mark.parametrize("junk", [49, 50])
async def test_the_persons_own_device_is_listed_or_the_list_says_it_is_cut(
    dashboard_client: AsyncClient, db: AsyncSession, junk: int
) -> None:
    """49 is the control: a client can put any number of ids beside someone else's."""
    db.add_all(
        [_event("a", user_id="alice", device_id=f"0{n:03}") for n in range(junk)]
    )
    db.add(_event("a", user_id="alice", device_id="real-phone"))
    await db.flush()
    page = (await dashboard_client.post("/data/person", data={"person": "alice"})).text
    listed = 'value="real-phone"' in page
    assert listed or "There are more ids than these" in page
    form = {"person": "alice", "page": "2"}
    rest = (await dashboard_client.post("/data/person", data=form)).text
    assert listed != ('value="real-phone"' in rest)


async def test_the_forms_that_carry_an_id_never_put_it_in_a_url(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    """Without htmx (script blocked, failed, not yet run) a browser submits a form with no method
    as GET to the page's own URL, its fields in the query string."""
    db.add(_event("a", user_id="alice", device_id="d"))
    await db.flush()
    page = (await dashboard_client.get("/data/")).text
    found = (await dashboard_client.post("/data/person", data={"person": "alice"})).text
    forms = [
        f
        for f in re.findall(r"<form.*?</form>", page + found, re.DOTALL)
        if 'name="person"' in f
    ]
    assert forms
    bare = [f for f in forms if not re.search(r'\smethod="post"', f.split(">")[0])]
    assert not bare, f"{len(bare)} of {len(forms)}: {bare[0].split('>')[0]}"


@pytest.mark.parametrize("typed", ["alice", " alice", "alice "])
async def test_a_pasted_space_does_not_answer_that_nothing_is_held(
    dashboard_client: AsyncClient, db: AsyncSession, typed: str
) -> None:
    db.add(_event("a", user_id="alice"))
    await db.flush()
    page = (await dashboard_client.post("/data/person", data={"person": typed})).text
    assert "Nothing is stored under this id" not in page


async def test_a_refused_id_reaches_no_log_line(
    dashboard_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    for person in ("secret-person" * 100, "secret-person\x00"):
        r = await dashboard_client.post("/data/person", data={"person": person})
        assert r.status_code == 422
    assert "secret-person" not in "".join(str(x.__dict__) for x in caplog.records)


_SERVE_AND_PURGE = """
import sys
import app.jobs.retention_job as job
job.FIRST_PASS_SECONDS = int(sys.argv.pop())
"""


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("purging", [False, True])
def test_a_stop_during_a_pass_fits_the_grace(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, frozen: bool, purging: bool
) -> None:
    """The pass waits on a locked table; then the database may stop answering; then the stop."""
    import os
    import signal
    import threading
    import time

    import asyncpg
    from sqlalchemy.engine import make_url

    import tests.test_server_process as process
    from tests.redis_proxy import StallingProxy

    url = make_url(os.environ["DATABASE_URL"])
    locked, release = threading.Event(), threading.Event()
    waiting: list[int] = []

    def hold() -> None:
        async def run() -> None:
            conn = await asyncpg.connect(
                user=url.username,
                password=url.password,
                host=url.host,
                port=url.port or 5432,
                database=url.database,
            )
            async with conn.transaction():
                await conn.execute("LOCK TABLE events IN ACCESS EXCLUSIVE MODE")
                locked.set()
                while not release.is_set():
                    waiting.append(
                        await conn.fetchval(
                            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database"
                            " WHERE NOT l.granted AND d.datname = current_database()"
                        )
                    )
                    await asyncio.sleep(0.1)
            await conn.close()

        asyncio.run(run())

    holder = threading.Thread(target=hold)
    holder.start()
    assert locked.wait(10)
    proxy = StallingProxy(url.host or "", url.port or 5432)
    proxy.start()
    monkeypatch.setattr(
        process,
        "_SERVE",
        _SERVE_AND_PURGE.replace("sys.argv.pop()", "0" if purging else "600")
        + process._SERVE,
    )
    through = url.set(host="127.0.0.1", port=proxy.port_listening)
    env = {
        "DATABASE_URL": through.render_as_string(hide_password=False),
        "EVENT_RETENTION_DAYS": "30",
    }
    server = process.Server(env)
    try:
        server.wait_for(process.UP)
        time.sleep(1.5)
        assert (waiting[-1] > 0) == purging
        if frozen:
            proxy.stall()
        started = time.monotonic()
        server.process.send_signal(signal.SIGTERM)
        try:
            server.process.wait(40)
        finally:
            seconds = time.monotonic() - started
        assert seconds < process.STOP_GRACE_SECONDS
    finally:
        server.close()
        release.set()
        holder.join(10)
        proxy.stop()


@pytest.mark.parametrize("person", ["x y", "  "])
async def test_every_id_the_page_lists_can_be_looked_up(
    dashboard_client: AsyncClient, db: AsyncSession, person: str
) -> None:
    db.add(_event("a", user_id=person, device_id="d1"))
    await db.flush()
    page = (await dashboard_client.post("/data/person", data={"person": "d1"})).text
    assert f'value="{person}"' in page
    r = await dashboard_client.post("/data/person", data={"person": person})
    assert r.status_code == 200


@pytest.mark.db
@pytest.mark.parametrize(("devices", "width"), [(1_000, 64), (80_000, 255)])
async def test_an_id_on_many_devices_is_erased_quickly_once_the_planner_knows_them(
    db: AsyncSession, devices: int, width: int
) -> None:
    n = {"n": devices, "copies": width // 32 + 1, "width": width}
    await db.execute(
        text(
            "INSERT INTO events (id, app_id, name, timestamp, received_at, user_id, device_id)"
            " SELECT gen_random_uuid(), 'a', 'tap', now(), now(), 'alice',"
            " left(repeat(md5(n::text), :copies), :width) FROM generate_series(1, :n) n"
        ),
        n,
    )
    await db.execute(
        text(
            "INSERT INTO events (id, app_id, name, timestamp, received_at, user_id, device_id)"
            " SELECT gen_random_uuid(), 'a', 'tap', now(), now(), 'u' || n % 170,"
            " 'honest' || n % 170 FROM generate_series(1, 20000) n"
        )
    )
    await db.execute(
        text(
            "INSERT INTO devices (app_id, device_id, first_seen, last_seen)"
            " SELECT DISTINCT app_id, device_id, now(), now() FROM events"
        )
    )
    await db.execute(text("ANALYZE events"))
    await db.execute(text("ANALYZE devices"))
    await db.execute(text("SET LOCAL statement_timeout = '20s'"))
    erased = await ErasureCoreService(db).erase("alice", None)
    assert (erased.events, erased.devices) == (devices, devices)


@pytest.mark.db
@pytest.mark.parametrize("lost", ["closed", "silent"])
async def test_a_lost_connection_does_not_end_retention(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """closed is the control. The network works again at once; only the pass's connection is gone."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    async with get_db_context() as db:
        db.add(_event("a", datetime.now(UTC) - timedelta(days=40)))
    transports: list[Any] = []

    @asynccontextmanager
    async def context() -> AsyncIterator[AsyncSession]:
        async with get_db_context() as session:
            if not transports:
                raw = await (await session.connection()).get_raw_connection()
                assert raw.driver_connection is not None
                transport = raw.driver_connection._transport
                transports.append(transport)
                if lost == "silent":
                    transport.pause_reading()  # no reply arrives any more, and no FIN
                else:
                    transport.abort()
            yield session

    monkeypatch.setattr(job, "get_db_context", context)
    monkeypatch.setattr(job, "FIRST_PASS_SECONDS", 0)
    monkeypatch.setattr(job, "STEP_SECONDS", 2)
    monkeypatch.setattr(job, "RETRY_SECONDS", 0.5)
    task = job.start_retention()
    try:
        left = 1
        for _ in range(60):
            await asyncio.sleep(0.25)
            async with get_db_context() as db:
                left = await _events(db, "a")
            if left == 0:
                break
        assert left == 0
    finally:
        if lost == "silent":
            transports[0].resume_reading()
        await job.stop_retention(task)


@pytest.mark.parametrize(("deleted", "waits"), [(3, "PASS"), (None, "RETRY")])
async def test_a_pass_left_to_another_process_is_tried_again_within_the_hour(
    monkeypatch: pytest.MonkeyPatch, deleted: int | None, waits: str
) -> None:
    """The process holding the lock may be gone, its connection not yet given up by the server."""

    async def run() -> int | None:
        return deleted

    monkeypatch.setattr(job, "run_pass", run)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await job._run_forever()
    assert slept == [job.FIRST_PASS_SECONDS, getattr(job, f"{waits}_SECONDS")]
