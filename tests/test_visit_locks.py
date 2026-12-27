"""A website's lock: waiting posts, work done at once, and rows beside a rebuild (docs/adrs/005)."""

import asyncio
import fcntl
import json
import logging
import random
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from httpx import AsyncClient
from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v2.routers.events_router import create_events_by_project_id
from app.api.v2.routers.web_router import create_web_events
from app.core.config import settings
from app.core.site_auth import SitePost
from app.crud import erasure_crud as erasure_module
from app.crud.visit_crud import visit_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.models.page_view_model import PageView
from app.models.visit_model import Visit
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.event_core_service import EventCoreService, WebsiteBusy
from app.services.core.retention_core_service import RetentionCoreService
from tests.test_visit_rows import (
    NOW,
    SITE,
    _app,
    _ingest,
    _random_events,
    _rows,
    _sent,
)

pytestmark = pytest.mark.db
OLD = NOW - timedelta(days=40)
DAY = datetime.combine(OLD.date(), datetime.min.time(), UTC)
CHROME = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)


@pytest_asyncio.fixture
async def alone(real_commits: None) -> AsyncIterator[None]:
    """One such test at a time: the workers share a server of 100 connections, and one pool takes 60."""
    with (Path(tempfile.gettempdir()) / "visit-locks").open("w") as held:
        await asyncio.to_thread(fcntl.flock, held, fcntl.LOCK_EX)
        yield
        from app.db.database import async_engine

        await async_engine.dispose()


def _apps() -> list[App]:
    site, phone = _app(), _app("phone", AppKind.MOBILE)
    site.project_id, phone.project_id = "7000000000000001", "7000000000000002"
    phone.public_id = "phone_public_id_1234567890"
    return [site, phone]


def _view() -> dict[str, Any]:
    return {
        "visitor_id": uuid4().hex,
        "session_id": uuid4().hex,
        "visitor_kept": True,
        "events": [
            {
                "id": uuid4().hex,
                "type": "view",
                "view_id": uuid4().hex,
                "timestamp": NOW.isoformat(),
                "path": "/",
            }
        ],
    }


async def _beacon(client: AsyncClient) -> int:
    """One anonymous post, all of them from one address."""
    answer = await client.post(
        "/api/v2/web/7000000000000001/events",
        json=_view(),
        headers={"Origin": "https://www.example.com", "User-Agent": CHROME},
    )
    return answer.status_code


def _request(body: dict[str, Any]) -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode()}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [],
        "client": ("198.51.100.1", 1),
        "state": {},
    }
    return Request(scope, receive)


async def _refusal(route: Callable[[AsyncSession], Awaitable[object]]) -> object:
    """What the route function answers a post it refuses: (status, Retry-After), else None. Called
    without HTTP, so that the suite's check for a 5xx stays on for the ingest routes."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        try:
            await route(db)
        except HTTPException as refused:
            return refused.status_code, (refused.headers or {}).get("Retry-After")
        await db.commit()
    return None


async def _refused_beacon() -> object:
    return await _refusal(
        lambda db: create_web_events(
            _request(_view()),
            SitePost(SITE, "198.51.100.1"),
            CHROME,
            "https://www.example.com",
            db,
        )
    )


async def _phone(client: AsyncClient) -> str:
    """A mobile app's post: its status, or the error the server answered 500 for."""
    try:
        answer = await client.post(
            "/api/v2/events/7000000000000002",
            json=_sent(visitor="iphone"),
            auth=("phone_public_id_1234567890", ""),
        )
    except Exception as error:
        return type(error).__name__
    return str(answer.status_code)


# ── the waiting posts take every connection ──


@pytest.mark.parametrize("posts", [10, 70], ids=["control", "one address"])
async def test_posts_waiting_for_a_website_leave_other_apps_a_connection(
    alone: None, client: AsyncClient, posts: int
) -> None:
    """The website's lock is held (as by a purge, rebuild or erasure) while one address posts."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add_all(_apps())
        await db.commit()
    assert await _beacon(client) == 204
    async with AsyncSessionLocal() as owner:
        await visit_crud.rebuild(owner, SITE)
        waiting = [asyncio.create_task(_refused_beacon()) for _ in range(posts)]
        await asyncio.wait(waiting, timeout=2)
        began = time.monotonic()
        phone = await _phone(client)
        took = time.monotonic() - began
        ready = (await client.get("/health/ready")).status_code
        await owner.commit()
        answers = await asyncio.gather(*waiting, return_exceptions=True)
    kinds = sorted(
        {str(a) if isinstance(a, int) else type(a).__name__ for a in answers}
    )
    assert (phone[0], ready) == ("2", 200), (phone, took, kinds, ready)


async def test_posts_go_on_while_a_day_is_purged(
    alone: None, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    old = NOW - timedelta(days=40)
    async with AsyncSessionLocal() as db:
        db.add_all(_apps())
        event = _random_events(random.Random(1), 1)[0]
        await db.execute(insert(Event), [{**event, "received_at": old}])
        await db.commit()
    async with AsyncSessionLocal() as purging:
        assert await RetentionCoreService(purging).purge_day(SITE, old.date(), NOW) == 1
        assert await _beacon(client) == 204
        await purging.commit()


async def test_a_post_that_waited_too_long_is_refused_and_stores_nothing(
    alone: None,
) -> None:
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add_all(_apps())
        await db.commit()
    event = _sent()

    async def by_dsn(db: AsyncSession) -> object:
        return await create_events_by_project_id(_request(event), SITE, db)

    async with AsyncSessionLocal() as owner:
        await visit_crud.rebuild(owner, SITE)
        assert await _refused_beacon() == (503, "5")
        assert await _refusal(by_dsn) == (503, "5")
        await owner.commit()
    assert await _refusal(by_dsn) is None
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(Event)) == 1
        assert len(await _rows(db, Visit)) == 1


# ── the same rows in whatever order ──


@pytest.mark.parametrize(
    "stretches", [("1", "2", "3"), ("0.1", "0.2", "0.3")], ids=["control", "fractions"]
)
async def test_fractions_of_a_millisecond_add_up_alike_in_any_order(
    db: Any, stretches: tuple[str, ...]
) -> None:
    db.add(_app())
    await db.flush()
    for visit, order in (("a", stretches), ("b", stretches[::-1])):
        for ago, value in enumerate(order):
            await _ingest(
                db,
                _sent("page_left", visit=visit, ago=ago, view_id="v", visible_ms=value),
            )
    sums = (await db.scalars(select(Visit.visible_ms))).all()
    assert len(set(sums)) == 1, sums


# ── a rebuild after an erasure or a purge ──


@pytest.mark.parametrize("shared", [False, True], ids=["control", "signed in midway"])
async def test_a_rebuild_after_an_erasure_writes_nothing_of_theirs(
    db: Any, shared: bool
) -> None:
    db.add(_app())
    await db.flush()
    await _ingest(db, _sent(visitor="d1", visit="s1", screen="/before", ago=90))
    await _ingest(
        db,
        _sent(
            visitor="d1",
            visit="s1" if shared else "s2",
            screen="/in",
            user="ann@x.example",
        ),
    )
    await ErasureCoreService(db).erase("ann@x.example", None)
    assert len(await _rows(db, Visit)) == (0 if shared else 1)
    await visit_crud.rebuild(db, SITE)
    assert (await db.scalars(select(PageView.path))).all() == ["/before"]
    assert (await db.scalars(select(Visit.exit))).all() == ["/before"]


# ── every lock at once ──


@pytest.mark.parametrize("seed", range(3))
async def test_everything_at_once_neither_deadlocks_nor_differs_from_a_rebuild(
    alone: None, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    from app.db.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    rng = random.Random(seed)
    old = NOW - timedelta(days=40)
    sites = [SITE, "other", "third"]
    async with AsyncSessionLocal() as db:
        db.add_all([_app(site) for site in sites])
        for site in sites:
            await db.execute(
                text("""INSERT INTO events (id, app_id, name, timestamp, received_at, session_id,
                device_id, platform, properties) SELECT gen_random_uuid(), :site, 'screen_viewed',
                :old, :old, 'o' || n, 'od' || n, 'web', '{"screen": "/"}'
                FROM generate_series(1, 3000) n"""),
                {"site": site, "old": old},
            )
            await visit_crud.rebuild(db, site)
        await db.commit()

    async def post(turn: int) -> None:
        events = []
        for _ in range(40):
            who = rng.randrange(8)
            events.append(
                _sent(
                    rng.choice(["screen_viewed", "page_left", "link_clicked"]),
                    f"d{who}",
                    f"s{who}",
                    rng.randrange(50),
                    f"u{who}",
                    view_id=f"v{rng.randrange(6)}",
                    visible_ms="10",
                )
            )
        while True:
            async with AsyncSessionLocal() as db:
                try:
                    await _ingest(db, *events, app=sites[turn % 3])
                except WebsiteBusy:
                    continue
                await db.commit()
                return

    async def erase(turn: int) -> None:
        async with AsyncSessionLocal() as db:
            person = f"{'ud'[turn % 2]}{turn % 8}"
            await ErasureCoreService(db).erase(person, None if turn % 3 else SITE)
            await db.commit()

    async def rebuild(turn: int) -> None:
        async with AsyncSessionLocal() as db:
            await visit_crud.rebuild(db, sites[turn % 3])
            await db.commit()

    async def purge(turn: int) -> None:
        async with AsyncSessionLocal() as db:
            await RetentionCoreService(db).purge_day(sites[turn % 3], old.date(), NOW)
            await db.commit()

    async with asyncio.timeout(90):
        for _ in range(4):
            work: list[Any] = [post(turn) for turn in range(10)]
            work += [erase(rng.randrange(24)) for _ in range(4)]
            work += [rebuild(rng.randrange(3)), purge(rng.randrange(3))]
            rng.shuffle(work)
            results = await asyncio.gather(*work, return_exceptions=True)
            errors = [r for r in results if isinstance(r, BaseException)]
            assert not errors, [
                str(e.orig)[:300] if isinstance(e, DBAPIError) else repr(e)
                for e in errors
            ]
    async with AsyncSessionLocal() as db:
        found = [await _rows(db, table) for table in (PageView, Visit)]
        for site in sites:
            await visit_crud.rebuild(db, site)
        assert found == [await _rows(db, table) for table in (PageView, Visit)]


# ── no id in a log or a trace ──


async def test_no_id_reaches_a_log_or_a_span(
    db: Any, span_exporter: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    db.add(_app())
    await db.flush()
    ids = ["secretdevice", "secretvisit", "secretuser", "secretview"]
    await _ingest(db, _sent(visitor=ids[0], visit=ids[1], user=ids[2], view_id=ids[3]))
    await visit_crud.rebuild(db, SITE)
    await ErasureCoreService(db).erase(ids[2], None)
    spans = [
        json.dumps(dict(s.attributes or {}), default=str)
        for s in span_exporter.get_finished_spans()
    ]
    logs = [f"{r.getMessage()} {vars(r)}" for r in caplog.records]
    assert spans and logs
    # The client library's own debug records are off in every environment.
    logs = [line for line in logs if "'name': 'app" in line]
    assert not [line for line in [*spans, *logs] if any(i in line for i in ids)]


# ── a mobile app's post beside a held website ──


async def test_the_ingest_service_of_a_mobile_app_never_waits(alone: None) -> None:
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add_all(_apps())
        await db.commit()
    async with AsyncSessionLocal() as owner, AsyncSessionLocal() as post:
        await visit_crud.rebuild(owner, SITE)
        async with asyncio.timeout(3):
            await EventCoreService(post).ingest("phone", _sent(), "198.51.100.1")


# ── what an erasure leaves ──


@pytest.mark.parametrize("seed", range(6))
async def test_what_an_erasure_leaves_is_what_the_events_left_say(
    db: Any, seed: int
) -> None:
    """Odd ids and properties: every row left has an event, and equals a rebuild's unless the visit
    was shared with the person erased."""
    rng = random.Random(seed)
    events = _random_events(rng, 200)
    odd = [1, 1.0, True, None, {"a": "b"}, ["x"], "", " ", "v1"]
    for event in events:
        event["user_id"] = rng.choice(["ann", "bob", None])
        event["session_id"] = rng.choice([None, "", " ", *(f"s{n}" for n in range(60))])
        event["properties"]["view_id"] = rng.choice(odd)
        event["properties"]["screen"] = rng.choice(["/", "/" + "x" * 700, 5, "\u200b"])
    await db.execute(insert(Event), events)
    await visit_crud.rebuild(db, SITE)
    await ErasureCoreService(db).erase("ann", rng.choice([SITE, None]))
    left = [await _rows(db, table) for table in (PageView, Visit)]
    await visit_crud.rebuild(db, SITE)
    again = [await _rows(db, table) for table in (PageView, Visit)]
    assert left[0] and left[1]
    for table in (0, 1):
        assert all(row in again[table] for row in left[table])


@pytest.mark.parametrize("crosses", [False, True], ids=["control", "crosses midnight"])
async def test_a_rebuild_after_a_purge_makes_what_is_left_of_a_page_view(
    db: Any, monkeypatch: pytest.MonkeyPatch, crosses: bool
) -> None:
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    db.add(_app())
    midnight = datetime.combine(
        (NOW - timedelta(days=30)).date(), datetime.min.time(), UTC
    )
    leave = midnight + timedelta(minutes=5 if crosses else -1)
    base = {"app_id": SITE, "session_id": "s", "device_id": "d"}
    said = {"screen": "/", "view_id": "v", "visible_ms": "600000"}
    await db.execute(
        insert(Event),
        [
            {
                **base,
                "id": uuid4(),
                "name": name,
                "timestamp": at,
                "received_at": at,
                "properties": said,
            }
            for name, at in (
                ("screen_viewed", midnight - timedelta(minutes=5)),
                ("page_left", leave),
            )
        ],
    )
    await visit_crud.rebuild(db, SITE)
    day = (midnight - timedelta(days=1)).date()
    assert await RetentionCoreService(db).purge_day(SITE, day, NOW)
    assert await _rows(db, PageView) == []
    await visit_crud.rebuild(db, SITE)
    left = (await db.scalars(select(PageView.views))).all()
    assert left == ([0] if crosses else [])


# ── a purge and an erasure beside posts ──


def _what(error: BaseException) -> str:
    if isinstance(error, DBAPIError):
        return f"sqlstate {getattr(error.orig, 'sqlstate', None)}"
    return type(error).__name__


@pytest.mark.parametrize("both", [False, True], ids=["control", "three old views"])
async def test_a_purge_survives_one_sender_posting_departures_from_old_views(
    alone: None, monkeypatch: pytest.MonkeyPatch, both: bool
) -> None:
    """The timing is fixed. Of three page views of the day, `crossing` updates the first by
    key and then needs the second, which another post of the sender's (`slow`) has; the purge has
    deleted the third and comes to the first."""
    from app.db.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    ids = [f"v{n}" for n in range(3)]
    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.execute(
            insert(Event),
            [
                {
                    "id": UUID(int=n + 1),
                    "app_id": SITE,
                    "name": "screen_viewed",
                    "timestamp": OLD,
                    "received_at": OLD,
                    "session_id": f"s-{view}",
                    "device_id": "",
                    "properties": {"screen": "/", "view_id": view},
                }
                for n, view in enumerate(ids)
            ],
        )
        await db.commit()
        # Views arrive in any order; here the last by key was sent first.
        await visit_crud.rebuild(db, SITE)
        by_key = (
            await db.scalars(select(PageView.session_id).order_by(PageView.view_key))
        ).all()
        await db.rollback()
        for place, visit in enumerate((by_key[2], by_key[0], by_key[1])):
            await db.execute(
                text("UPDATE events SET received_at = :at WHERE session_id = :visit"),
                {"at": DAY + timedelta(seconds=place), "visit": visit},
            )
        await db.execute(
            text("""INSERT INTO events (id, app_id, name, timestamp, received_at, session_id,
            platform, properties) SELECT gen_random_uuid(), 'www', 'screen_viewed',
            CAST(:old AS timestamptz), CAST(:old AS timestamptz) + n * interval '1 minute', 'other' || n, 'web', '{"screen": "/"}'
            FROM generate_series(1, 1400) n"""),
            {"old": DAY},
        )
        for event_id in (
            await db.scalars(select(Event.id).order_by(Event.received_at).limit(3))
        ).all():
            await visit_crud.merge(db, SITE, [event_id])
        others = select(Event.id).order_by(Event.received_at).offset(3)
        await visit_crud.merge(db, SITE, (await db.scalars(others)).all())
        await db.execute(text("ANALYZE page_views"))
        await db.commit()

    def leave(visit: str | None) -> dict[str, Any]:
        assert visit is not None
        return _sent("page_left", "", visit, view_id=visit.removeprefix("s-"))

    outcome: dict[str, str] = {}

    async def purge() -> None:
        async with AsyncSessionLocal() as db:
            try:
                await RetentionCoreService(db).purge_day(SITE, OLD.date(), NOW)
                await db.commit()
                outcome["purge"] = "ok"
            except Exception as error:
                outcome["purge"] = _what(error)

    async def crossing() -> None:
        async with AsyncSessionLocal() as db:
            try:
                visits = by_key if both else by_key[:2]
                await _ingest(db, *(leave(visit) for visit in visits))
                await db.commit()
                outcome["post"] = "ok"
            except Exception as error:
                outcome["post"] = _what(error)

    async with AsyncSessionLocal() as slow:
        await _ingest(slow, leave(by_key[1]))
        posting = asyncio.create_task(crossing())
        await asyncio.sleep(0.3)
        purging = asyncio.create_task(purge())
        await asyncio.sleep(0.3)
        await slow.commit()
    await asyncio.gather(purging, posting)
    assert outcome["purge"] == "ok" and outcome["post"] in ("ok", "WebsiteBusy"), (
        outcome
    )


@pytest.mark.parametrize("registered", [True, False], ids=["control", "key only"])
async def test_a_phone_apps_post_goes_in_while_another_person_is_erased(
    alone: None, registered: bool
) -> None:
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        if registered:
            db.add(_app("phone", AppKind.MOBILE))
            await db.flush()
        await _ingest(db, _sent(visitor="d1", user="ann"), app="phone")
        await db.commit()
    async with AsyncSessionLocal() as erasing, AsyncSessionLocal() as post:
        await ErasureCoreService(erasing).erase("ann", None)
        try:
            await _ingest(post, _sent(visitor="d2", user="bob"), app="phone")
            answer = "stored"
        except WebsiteBusy:
            answer = "refused"
        await post.rollback()
        await erasing.rollback()
    assert answer == "stored"


@pytest.mark.parametrize("post_first", [True, False])
async def test_a_departure_during_the_purge_leaves_no_row_of_the_day(
    alone: None, monkeypatch: pytest.MonkeyPatch, post_first: bool
) -> None:
    from app.db.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.execute(
            insert(Event),
            [
                {
                    "id": uuid4(),
                    "app_id": SITE,
                    "name": "screen_viewed",
                    "timestamp": OLD,
                    "received_at": OLD,
                    "session_id": "s",
                    "device_id": "d",
                    "properties": {"screen": "/", "view_id": "v"},
                }
            ],
        )
        await visit_crud.rebuild(db, SITE)
        await db.commit()

    async def purge(db: Any) -> None:
        assert await RetentionCoreService(db).purge_day(SITE, OLD.date(), NOW) == 1

    async def post(db: Any) -> None:
        await _ingest(db, _sent("page_left", "d", "s", view_id="v", visible_ms="5"))

    async with AsyncSessionLocal() as one, AsyncSessionLocal() as two:
        first, second = (post, purge) if post_first else (purge, post)
        await first(one)
        waiting = asyncio.create_task(second(two))
        await asyncio.sleep(0.4)
        assert not waiting.done()
        await one.commit()
        await waiting
        await two.commit()
    async with AsyncSessionLocal() as db:
        for table in (PageView, Visit):
            oldest = await db.scalar(select(func.min(table.received_at)))
            assert oldest is None or oldest > NOW - timedelta(days=1)


async def test_the_wait_limit_ends_with_the_posts_transaction(alone: None) -> None:
    from app.db.database import AsyncSessionLocal

    show = text("SELECT current_setting('lock_timeout'), pg_backend_pid()")
    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.commit()
    for finish in ("commit", "rollback"):
        async with AsyncSessionLocal() as db:
            await _ingest(db, _sent())
            during = (await db.execute(show)).one()
            await getattr(db, finish)()
        async with AsyncSessionLocal() as db:
            after = (await db.execute(show)).one()
        assert during[0] == "1s" and after[0] == "0" and during[1] == after[1]


async def test_tabs_of_one_visit_posting_at_once_are_all_stored(alone: None) -> None:
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add(_app())
        await db.commit()

    async def tab(n: int) -> None:
        async with AsyncSessionLocal() as db:
            await _ingest(
                db, _sent(view_id=f"v{n}"), _sent("page_left", view_id=f"v{n}")
            )
            await db.commit()

    for lap in range(5):
        await asyncio.gather(*(tab(lap * 20 + n) for n in range(20)))
    async with AsyncSessionLocal() as db:
        [visit] = (await db.scalars(select(Visit))).all()
        assert visit.page_views == 100


async def test_an_erasure_everywhere_leaves_a_website_it_does_not_hold(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's first event on a second website arrives while they are being erased."""
    from app.db.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        db.add_all([_app(), _app("other")])
        await db.flush()
        await _ingest(db, _sent(visitor="ann", user="ann"))
        await db.commit()

    hold = vars(erasure_module)["hold_websites"]

    async def held_then_posted(db: AsyncSession, app_ids: Sequence[str]) -> None:
        await hold(db, app_ids)
        async with AsyncSessionLocal() as poster:
            await _ingest(poster, _sent(visitor="ann", user="ann"), app="other")
            await poster.commit()

    monkeypatch.setattr(erasure_module, "hold_websites", held_then_posted)
    async with AsyncSessionLocal() as db:
        await ErasureCoreService(db).erase("ann", None)
        await db.commit()
        found = [await _rows(db, table) for table in (PageView, Visit)]
        await visit_crud.rebuild(db, "other")
        assert found == [await _rows(db, table) for table in (PageView, Visit)]
        assert await db.scalar(select(func.count()).select_from(Event)) == 1
