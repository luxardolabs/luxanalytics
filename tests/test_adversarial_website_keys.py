"""Attacks on the request limit's memory of the websites' keys: what a new website, a race, a refused
change, a stranger, a cut or silent database and a stop of the real process do to it."""

import asyncio
import base64
import logging
import os
import signal
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Request
from fastapi.responses import Response
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import tests.test_server_process as process
from app.core import site_auth
from app.core.config import settings
from app.core.site_sender import budget_address, know_key
from app.db.database import AsyncSessionLocal, async_engine, get_db_context
from app.jobs import website_keys_job
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.services.core.app_core_service import AppCoreService
from app.services.views.apps_view_service import AppsViewService
from tests.redis_proxy import StallingProxy

pytestmark = pytest.mark.db

PATH = "/apps/www/dsn"
SITE_SERVER = "203.0.113.10"
VISITOR = "203.0.113.77"
# Past RATE_LIMIT_REQUESTS (100 a minute).
MANY = 110


def _website(app_id: str = "www", project_id: str = "7000000000000051") -> App:
    return App(
        id=uuid4(),
        public_id=uuid4().hex,
        project_id=project_id,
        app_id=app_id,
        name="Site",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = _website()
    db.add(app)
    await db.flush()
    return app


async def _committed_site() -> App:
    async with AsyncSessionLocal() as session:
        app = _website()
        session.add(app)
        await session.commit()
        return app


def _basic(key: str) -> str:
    return "Basic " + base64.b64encode(f"{key}:".encode()).decode()


def _believed(project_id: str, key: str) -> bool:
    headers = {"authorization": _basic(key), "x-visitor-address": VISITOR}
    raw = [(name.encode(), value.encode()) for name, value in headers.items()]
    scope = {"type": "http", "headers": raw, "client": ("127.0.0.1", 1)}
    return budget_address(Request(scope), project_id) == VISITOR


async def _visit(
    client: AsyncClient, project_id: str, key: str, n: int, origin: str = "www"
) -> int:
    view = {
        "id": uuid4().hex,
        "type": "view",
        "view_id": uuid4().hex,
        "timestamp": "2026-12-26T12:00:00.000Z",
        "path": "/about",
    }
    answer = await client.post(
        f"/api/v2/web/{project_id}/events",
        json={"visitor_id": uuid4().hex, "session_id": uuid4().hex, "events": [view]},
        headers={
            "Origin": f"https://{origin}.example.com",
            "Authorization": _basic(key),
            "X-Visitor-Address": f"198.51.{n // 250}.{n % 250}",
            "X-Forwarded-For": SITE_SERVER,
        },
    )
    return answer.status_code


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry for each time the websites' keys are read again."""
    seen: list[None] = []
    real = site_auth.know_websites

    async def counted() -> None:
        seen.append(None)
        await real()

    monkeypatch.setattr(site_auth, "know_websites", counted)
    return seen


# ── a website that is made while the app runs ──


@pytest.mark.parametrize("spent", [False, True], ids=["control-quiet", "budget-spent"])
async def test_a_website_made_again_counts_visits_as_soon_as_the_site_has_its_key(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, spent: bool
) -> None:
    """The site's server went on posting for the website that was deleted, then got the new DSN."""
    assert (await dashboard_client.delete("/apps/www")).status_code == 200
    if spent:
        for n in range(MANY):
            await _visit(dashboard_client, site.project_id, site.public_id, n)
    form = {
        "name": "Site",
        "app_id": "www2",
        "kind": "web",
        "allowed_hosts": "www.example.com",
    }
    assert (await dashboard_client.post("/apps/", data=form)).status_code == 200
    made = (await db.execute(select(App).where(App.app_id == "www2"))).scalar_one()
    assert (await _visit(dashboard_client, made.project_id, made.public_id, 200)) == 204


async def test_control_a_website_switched_on_again_is_known_at_once(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    form = {"name": "Site", "allowed_hosts": "www.example.com"}
    assert (await dashboard_client.put("/apps/www", data=form)).status_code == 200
    assert not _believed(site.project_id, site.public_id)
    form["is_active"] = "true"
    assert (await dashboard_client.put("/apps/www", data=form)).status_code == 200
    assert _believed(site.project_id, site.public_id)


# ── races ──


async def test_an_older_read_does_not_undo_a_newer_one(
    real_commits: None, dashboard_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The minute's read has its rows, the key is replaced and read, then the first read ends."""
    app = await _committed_site()
    real = AppCoreService.website_keys
    has_rows, go_on = asyncio.Event(), asyncio.Event()

    async def held(self: AppCoreService) -> list[tuple[str, str]]:
        rows = await real(self)
        if not has_rows.is_set():
            has_rows.set()
            await go_on.wait()
        return rows

    monkeypatch.setattr(AppCoreService, "website_keys", held)
    older = asyncio.create_task(site_auth.know_websites_again())
    await has_rows.wait()
    assert (await dashboard_client.post(PATH)).status_code == 200
    async with get_db_context() as db:
        after = (await db.execute(select(App.public_id))).scalar_one()
    assert _believed(app.project_id, after), "control: the newer read was applied"
    go_on.set()
    await older
    assert (
        _believed(app.project_id, app.public_id),
        _believed(app.project_id, after),
    ) == (False, True)


async def test_posts_under_way_do_not_bring_the_replaced_key_back(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    """Somebody who holds the leaked key posts without a pause while it is replaced."""
    app = await _committed_site()
    back, before, codes = 0, app.public_id, set()
    for n in range(40):
        posts = [
            asyncio.create_task(
                _visit(
                    dashboard_client, app.project_id, before, n * 30 + i, origin="evil"
                )
            )
            for i in range(30)
        ]
        await asyncio.sleep(0.002 * (n % 20))
        answer = await dashboard_client.post(
            PATH, headers={"X-Forwarded-For": f"192.0.2.{n}"}
        )
        assert answer.status_code == 200
        codes |= set(await asyncio.gather(*posts))
        back += _believed(app.project_id, before)
        async with get_db_context() as db:
            before = (await db.execute(select(App.public_id))).scalar_one()
    assert 403 in codes, "control: posts were judged right before the replacement"
    assert back == 0


# ── who can make the keys be read ──


async def test_a_stranger_or_a_refused_change_reads_nothing(
    client: AsyncClient, site: App, reads: list[None]
) -> None:
    form = {"name": "Site", "allowed_hosts": "www.example.com"}
    for n in range(20):
        headers = {"X-Forwarded-For": f"192.0.2.{n}"}
        await client.post(PATH, headers=headers)
        await client.put("/apps/www", data=form, headers=headers)
        await client.delete("/apps/www", headers=headers)
        await _visit(client, site.project_id, "nope", n)
    assert reads == []


async def test_a_refused_edit_reads_nothing_and_a_good_one_reads_once(
    dashboard_client: AsyncClient, site: App, sample_app: App, reads: list[None]
) -> None:
    bad = {"name": "Site", "allowed_hosts": "https://x/"}
    assert (await dashboard_client.put("/apps/www", data=bad)).status_code == 400
    assert (await dashboard_client.delete("/apps/none")).status_code == 404
    assert (await dashboard_client.post("/apps/none/dsn")).status_code == 404
    assert (
        await dashboard_client.post(f"/apps/{sample_app.app_id}/dsn")
    ).status_code == 404
    assert reads == []
    assert (await dashboard_client.post(PATH)).status_code == 200
    assert len(reads) == 1, "control"


async def test_a_replacement_that_does_not_commit_changes_nothing(
    real_commits: None,
    dashboard_client: AsyncClient,
    reads: list[None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = await _committed_site()
    know_key(app.project_id, app.public_id)
    real, answer = AsyncSession.commit, AppsViewService.new_dsn
    doomed: list[AsyncSession] = []

    async def rendered(self: AppsViewService, app_id: str) -> Response:
        response = await answer(self, app_id)
        doomed.append(self._core.db)
        return response

    async def cut(self: AsyncSession) -> None:
        if self in doomed:
            await self.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
        await real(self)

    monkeypatch.setattr(AppsViewService, "new_dsn", rendered)
    monkeypatch.setattr(AsyncSession, "commit", cut)
    try:
        status = (await dashboard_client.post(PATH)).status_code
    except Exception:
        status = 500
    monkeypatch.undo()
    async with get_db_context() as db:
        now = (await db.execute(select(App.public_id))).scalar_one()
    assert len(doomed) == 1, "control: the panel was rendered with the new key"
    assert (status, now, reads) == (500, app.public_id, [])
    assert _believed(app.project_id, app.public_id)


# ── a read that fails ──


async def test_a_read_that_is_cut_names_no_key_and_the_next_one_works(
    real_commits: None,
    span_exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = await _committed_site()
    formatter = logging.Formatter()
    with caplog.at_level(logging.DEBUG):
        async with get_db_context() as holder:
            await holder.execute(text("LOCK TABLE apps IN ACCESS EXCLUSIVE MODE"))
            task = asyncio.create_task(site_auth.know_websites_again())
            await asyncio.sleep(1)
            cut = await holder.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            assert cut.scalars().all() == [True]
            await task
    assert "could not be read" in caplog.text
    logged = "".join(str(r.__dict__) + formatter.format(r) for r in caplog.records)
    spans = "".join(s.to_json() for s in span_exporter.get_finished_spans())
    assert app.public_id not in logged
    assert app.public_id not in spans
    assert not _believed(app.project_id, app.public_id)
    await site_auth.know_websites_again()
    assert _believed(app.project_id, app.public_id)


async def test_reads_that_wait_are_ended_and_give_their_connections_up(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _committed_site()
    monkeypatch.setattr(site_auth, "READ_SECONDS", 0.3)
    monkeypatch.setattr(website_keys_job, "PASS_SECONDS", 0)
    async with get_db_context() as holder:
        await holder.execute(text("LOCK TABLE apps IN ACCESS EXCLUSIVE MODE"))
        task = website_keys_job.start_website_keys()
        await asyncio.gather(*(site_auth.know_websites_again() for _ in range(30)))
        await asyncio.sleep(1)
        assert not task.done()
        assert not _believed(app.project_id, app.public_id)
    async with asyncio.timeout(10):
        while not _believed(app.project_id, app.public_id):
            await asyncio.sleep(0.01)
    await website_keys_job.stop_website_keys(task)
    assert "Checked out connections: 0" in async_engine.pool.status()


# ── the real process ──

_ONE_SLOW = """
import asyncio
import app.core.site_auth as s
real, calls = s.know_websites, []
async def slow():
    calls.append(1)
    if len(calls) == 1:
        return await real()
    print("READING", flush=True)
    await asyncio.sleep({seconds})
    await real()
    print("READ", flush=True)
s.know_websites = slow
"""
_FAST = """
import app.core.site_auth as s
import app.jobs.website_keys_job as j
s.READ_SECONDS, j.PASS_SECONDS = {read}, {every}
"""
_NO_JOB = """
import asyncio
import app.jobs.website_keys_job as j
async def nothing():
    await asyncio.sleep(3600)
j._run_forever = nothing
"""
_RETENTION = "import app.jobs.retention_job as r\nr.FIRST_PASS_SECONDS = 2\n"


@contextmanager
def _served(
    monkeypatch: pytest.MonkeyPatch, first: str, env: dict[str, str] | None = None
) -> Iterator[process.Server]:
    monkeypatch.setattr(process, "_SERVE", first + process._SERVE)
    known = {"DATABASE_URL": os.environ["DATABASE_URL"], **(env or {})}
    with process._server(known, process.UP) as server:
        yield server


def _sql(*statements: str) -> Any:
    import asyncpg

    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")

    async def run() -> Any:
        connection = await asyncpg.connect(url.render_as_string(hide_password=False))
        try:
            for statement in statements:
                result = await connection.fetch(statement)
            return result
        finally:
            await connection.close()

    return asyncio.run(run())


PROJECT, KEY, NEW_KEY = "7000000000000061", "k" * 32, "n" * 32


def _insert_site() -> None:
    _sql(
        "INSERT INTO apps (id, public_id, project_id, app_id, name, kind, allowed_hosts,"
        " is_active, created_at, updated_at, app_metadata) VALUES (gen_random_uuid(),"
        f" '{KEY}', '{PROJECT}', 'www', 'Site', 'web', '{{www.example.com}}', true, now(),"
        " now(), '{}')"
    )


def _signed_in(server: process.Server) -> httpx.Client:
    base = f"http://127.0.0.1:{server.port}"
    answer = httpx.post(
        f"{base}/login",
        data={
            "username": settings.DASHBOARD_USERNAME,
            "password": settings.DASHBOARD_PASSWORD,
        },
        headers={"Host": "localhost"},
        timeout=30,
    )
    assert answer.status_code == 303, answer.text
    cookie = answer.headers["set-cookie"].partition(";")[0]
    return httpx.Client(
        base_url=base, headers={"Host": "localhost", "Cookie": cookie}, timeout=30
    )


def _process_believes(server: process.Server, key: str) -> bool:
    """A sender whose budget is touched once: beside a believed key the next post is another's."""
    sender = f"2001:db8:{uuid4().hex[:4]}:{uuid4().hex[:4]}::1"
    named = f"2001:db8:{uuid4().hex[:4]}:{uuid4().hex[:4]}::2"
    left = []
    for headers in (
        {},
        {"Authorization": _basic(key), "X-Visitor-Address": named},
    ):
        answer = httpx.post(
            f"http://127.0.0.1:{server.port}/api/v2/web/{PROJECT}/nothing",
            headers={"Host": "localhost", "X-Forwarded-For": sender, **headers},
            timeout=30,
        )
        left.append(int(answer.headers["x-ratelimit-remaining"]))
    return left[0] == left[1]


def test_a_slow_read_delays_neither_the_answer_nor_the_next_request(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_site()
    with (
        _served(monkeypatch, _ONE_SLOW.format(seconds=8)) as server,
        _signed_in(server) as browser,
    ):
        assert _process_believes(server, KEY)
        started = time.monotonic()
        replaced = browser.post(PATH)
        listed = browser.get("/apps/list")
        seconds = time.monotonic() - started
        server.wait_for("READING")
        assert "READ\n" not in server.log, "control: the read was still under way"
        assert (replaced.status_code, listed.status_code) == (200, 200)
        assert seconds < 7
        server.wait_for("READ\n")
        assert not _process_believes(server, KEY)
        log = server.log
    assert KEY not in log


def test_a_browser_that_hangs_up_does_not_stop_the_read(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_site()
    with (
        _served(monkeypatch, "") as server,
        _signed_in(server) as browser,
    ):
        assert _process_believes(server, KEY)
        with socket.create_connection(("127.0.0.1", server.port), 10) as conn:
            conn.sendall(
                f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n"
                f"Cookie: {browser.headers['cookie']}\r\n\r\n".encode()
            )
            server.wait_for("Website DSN replaced")
        time.sleep(4)
        now = _sql("SELECT public_id FROM apps")[0]["public_id"]
        assert now != KEY, "control: the key was replaced"
        assert not _process_believes(server, KEY)
        assert _process_believes(server, now)


def test_a_stop_during_a_read_after_an_answer_fits_the_grace(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_site()
    with (
        _served(monkeypatch, _ONE_SLOW.format(seconds=3600)) as server,
        _signed_in(server) as browser,
    ):
        assert browser.post(PATH).status_code == 200
        server.wait_for("READING")
        started = time.monotonic()
        server.process.send_signal(signal.SIGTERM)
        server.process.wait(60)
        seconds = time.monotonic() - started
        log = server.log
    assert "Database connections closed" in log
    assert seconds < process.STOP_GRACE_SECONDS


@contextmanager
def _database_proxy() -> Iterator[tuple[StallingProxy, dict[str, str]]]:
    url = make_url(os.environ["DATABASE_URL"])
    proxy = StallingProxy(url.host or "", url.port or 5432)
    proxy.start()
    through = url.set(host="127.0.0.1", port=proxy.port_listening)
    try:
        yield proxy, {"DATABASE_URL": through.render_as_string(hide_password=False)}
    finally:
        proxy.stop()


def _until(true: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if true():
            return True
        time.sleep(0.5)
    return False


def test_the_job_outlives_a_database_that_went_silent(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_site()
    with _database_proxy() as (proxy, env):
        first = _FAST.format(read=1, every=1)
        with _served(monkeypatch, first, env) as server:
            assert _process_believes(server, KEY)
            proxy.stall()
            failed = "could not be read"
            assert _until(lambda: server.log.count(failed) >= 4, 60), server.log[-3000:]
            assert _process_believes(server, KEY), "the keys known stay"
            _sql(f"UPDATE apps SET public_id = '{NEW_KEY}'")
            proxy.resume()
            assert _until(lambda: _process_believes(server, NEW_KEY), 30), server.log[
                -3000:
            ]
            assert not _process_believes(server, KEY)
            log = server.log
    assert KEY not in log
    assert NEW_KEY not in log


@pytest.mark.parametrize("job", ["control-no-keys-job", "keys-job"])
def test_a_stop_with_everything_silent_fits_the_grace(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, job: str
) -> None:
    """The database, the trace collector and a request in flight, with the retention pass under way."""
    _insert_site()
    _sql(
        "INSERT INTO events (id, app_id, name, timestamp, received_at) SELECT"
        " gen_random_uuid(), 'www', 'x', now(), now() - make_interval(days => n)"
        " FROM generate_series(1, 60) n"
    )
    keys = _FAST.format(read=20, every=2) if job == "keys-job" else _NO_JOB
    with socket.socket() as collector, _database_proxy() as (proxy, env):
        collector.bind(("127.0.0.1", 0))
        collector.listen(50)
        port = collector.getsockname()[1]
        env |= {
            "EVENT_RETENTION_DAYS": "30",
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
        }
        with _served(monkeypatch, _RETENTION + keys, env) as server:
            proxy.stall()
            time.sleep(4)
            with socket.create_connection(("127.0.0.1", server.port), 10) as conn:
                conn.sendall(
                    f"POST /api/v2/web/{PROJECT}/events HTTP/1.1\r\nHost: localhost\r\n"
                    "Origin: https://www.example.com\r\nContent-Length: 2\r\n\r\n{}".encode()
                )
                time.sleep(1)
                started = time.monotonic()
                server.process.send_signal(signal.SIGTERM)
                server.process.wait(60)
                seconds = time.monotonic() - started
                log = server.log
    assert seconds < process.STOP_GRACE_SECONDS, f"{seconds:.2f} s"
