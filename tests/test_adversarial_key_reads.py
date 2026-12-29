"""Attacks on the numbering of the reads of the websites' keys, on the read after a create, and on the
root span of the job that reads them every minute."""

import asyncio
import random
import signal
import socket
import time
from itertools import count
from uuid import uuid4

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import tests.test_server_process as process
from app.core import site_auth
from app.core.site_sender import know_only
from app.db.database import AsyncSessionLocal, async_engine, get_db_context
from app.jobs import website_keys_job
from app.models.app_model import App
from app.services.core.app_core_service import AppCoreService
from app.services.views.apps_view_service import AppsViewService
from tests.test_adversarial_website_keys import (
    _FAST,
    KEY,
    NEW_KEY,
    PATH,
    _believed,
    _committed_site,
    _insert_site,
    _process_believes,
    _served,
    _signed_in,
    _sql,
    _until,
    _visit,
)

pytestmark = pytest.mark.db

FORM = {
    "name": "Site",
    "app_id": "made",
    "kind": "web",
    "allowed_hosts": "www.example.com",
}


async def _app(app_id: str) -> App:
    async with get_db_context() as db:
        return (await db.execute(select(App).where(App.app_id == app_id))).scalar_one()


async def _give_key(key: str) -> None:
    """Another process replaces the key: nothing here is told."""
    async with get_db_context() as db:
        await db.execute(update(App).values(public_id=key))


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    seen: list[None] = []
    real = site_auth.know_websites

    async def counted() -> None:
        seen.append(None)
        await real()

    monkeypatch.setattr(site_auth, "know_websites", counted)
    return seen


# ── the numbering ──


@pytest.mark.parametrize("seed", range(12))
async def test_overlapping_reads_end_with_the_truth(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Each change is followed by its read, as the routes do; reads before and after their rows are
    held for any time, and those of the minute may also fail or be cancelled."""
    site = await _committed_site()
    dice = random.Random(seed)
    real = AppCoreService.website_keys
    doomed: set[str] = set()

    async def held(self: AppCoreService) -> list[tuple[str, str]]:
        await asyncio.sleep(dice.random() * 0.03)
        rows = await real(self)
        await asyncio.sleep(dice.random() * 0.06)
        task = asyncio.current_task()
        if task is not None and task.get_name() in doomed:
            raise ConnectionResetError
        return rows

    monkeypatch.setattr(AppCoreService, "website_keys", held)
    keys, tasks = [site.public_id], []
    for n in range(40):
        kind = dice.choice(["change", "minute", "failed", "cancelled"])
        if kind == "change":
            keys.append(uuid4().hex)
            await _give_key(keys[-1])
        if kind == "failed":
            doomed.add(f"read-{n}")
        task = asyncio.create_task(site_auth.know_websites_again(), name=f"read-{n}")
        tasks.append(task)
        await asyncio.sleep(dice.random() * 0.02)
        if kind == "cancelled":
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert len(keys) > 3, "control: the key changed"
    believed = [key for key in keys if _believed(site.project_id, key)]
    assert believed == [keys[-1]]


@pytest.mark.parametrize("how", ["fails", "times-out", "cancelled"])
async def test_a_newest_read_that_ends_badly_blocks_no_later_one(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    site = await _committed_site()
    know_only([(site.project_id, site.public_id)])
    await _give_key(NEW_KEY)
    real = AppCoreService.website_keys

    async def bad(self: AppCoreService) -> list[tuple[str, str]]:
        await real(self)
        if how == "fails":
            raise ConnectionResetError
        await asyncio.sleep(3600)
        return []

    with monkeypatch.context() as patch:
        patch.setattr(AppCoreService, "website_keys", bad)
        patch.setattr(site_auth, "READ_SECONDS", 0.3)
        task = asyncio.create_task(site_auth.know_websites_again())
        await asyncio.sleep(0.1)
        if how == "cancelled":
            task.cancel()
        await asyncio.wait({task})
    assert _believed(site.project_id, site.public_id), "control: what was known stays"
    await site_auth.know_websites_again()
    assert not _believed(site.project_id, site.public_id)
    assert _believed(site.project_id, NEW_KEY)


async def test_an_older_read_after_a_failed_newest_is_repaired_by_the_next_pass(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = await _committed_site()
    real = AppCoreService.website_keys
    has_rows, go_on = asyncio.Event(), asyncio.Event()
    turns = count(1)

    async def held(self: AppCoreService) -> list[tuple[str, str]]:
        turn = next(turns)
        rows = await real(self)
        if turn == 1:
            has_rows.set()
            await go_on.wait()
        if turn == 2:
            raise ConnectionResetError
        return rows

    monkeypatch.setattr(AppCoreService, "website_keys", held)
    older = asyncio.create_task(site_auth.know_websites_again())
    await has_rows.wait()
    await _give_key(NEW_KEY)
    await site_auth.know_websites_again()
    go_on.set()
    await older
    await site_auth.know_websites_again()
    assert not _believed(site.project_id, site.public_id)
    assert _believed(site.project_id, NEW_KEY)


# ── the read after a create ──


@pytest.mark.parametrize(
    "wrong",
    [
        {"app_id": "www"},
        {"app_id": "gone"},
        {"app_id": ""},
        {"name": ""},
        {"allowed_hosts": ""},
        {"allowed_hosts": "https://x/"},
        {"kind": "tv"},
        {"retention_days": "-1"},
    ],
    ids=["taken", "deleted", "no-id", "no-name", "no-host", "url", "kind", "days"],
)
async def test_a_refused_create_reads_nothing_and_forgets_nothing(
    real_commits: None,
    dashboard_client: AsyncClient,
    reads: list[None],
    wrong: dict[str, str],
) -> None:
    site = await _committed_site()
    gone = {**FORM, "app_id": "gone"}
    assert (await dashboard_client.post("/apps/", data=gone)).status_code == 200
    assert (await dashboard_client.delete("/apps/gone")).status_code == 200
    assert len(reads) == 2, "control: a good create and a delete are read"
    answer = await dashboard_client.post("/apps/", data={**FORM, **wrong})
    assert answer.status_code == 400, answer.text
    assert len(reads) == 2
    assert _believed(site.project_id, site.public_id)


@pytest.mark.parametrize("broken", ["control", "commit", "list"])
async def test_a_create_that_fails_late_makes_and_reads_nothing(
    real_commits: None,
    dashboard_client: AsyncClient,
    reads: list[None],
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    real, commit = AppsViewService.list_with_toast, AsyncSession.commit
    doomed: list[AsyncSession] = []

    async def listed(self: AppsViewService, message: str) -> object:
        answer = await real(self, message)
        if broken == "list":
            raise RuntimeError("the list cannot be shown")
        if broken == "commit":
            doomed.append(self._core.db)
        return answer

    async def cut(self: AsyncSession) -> None:
        if self in doomed:
            await self.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
        await commit(self)

    with monkeypatch.context() as patch:
        patch.setattr(AppsViewService, "list_with_toast", listed)
        patch.setattr(AsyncSession, "commit", cut)
        try:
            status = (await dashboard_client.post("/apps/", data=FORM)).status_code
        except Exception:
            status = 500
    async with AsyncSessionLocal() as db:
        made = (await db.execute(select(App.app_id))).scalars().all()
    good = broken == "control"
    assert (status, made, len(reads)) == (
        200 if good else 500,
        ["made"] if good else [],
        1 if good else 0,
    )


async def test_two_creates_of_one_id_leave_the_winners_key_known(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    for n in range(8):
        form = {**FORM, "app_id": f"made{n}"}
        answers = await asyncio.gather(
            *(dashboard_client.post("/apps/", data=form) for _ in range(4))
        )
        codes = sorted(a.status_code for a in answers)
        assert codes == [200, 400, 400, 400]
        made = await _app(f"made{n}")
        assert _believed(made.project_id, made.public_id)


async def test_a_mobile_app_made_is_no_website(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    form = {"name": "Phone", "app_id": "phone", "kind": "mobile"}
    assert (await dashboard_client.post("/apps/", data=form)).status_code == 200
    made = await _app("phone")
    assert not _believed(made.project_id, made.public_id)


async def test_another_process_knows_a_website_from_its_first_accepted_post(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    """ADR-006, Consequences."""
    site = await _committed_site()
    assert not _believed(site.project_id, site.public_id)
    assert await _visit(dashboard_client, site.project_id, site.public_id, 1) == 204
    assert _believed(site.project_id, site.public_id)


# ── the job's root span ──


async def _one_pass_or_more(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(website_keys_job, "PASS_SECONDS", 0.05)
    task = website_keys_job.start_website_keys()
    await asyncio.sleep(1.5)
    assert not task.done()
    await website_keys_job.stop_website_keys(task)
    assert task.cancelled()


async def test_control_a_good_pass_is_a_trace_of_its_own_without_the_key(
    real_commits: None,
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = await _committed_site()
    await _one_pass_or_more(monkeypatch)
    spans = span_exporter.get_finished_spans()
    roots = [s for s in spans if s.name == "Jobs.website_keys"]
    assert len(roots) > 1
    assert all(s.parent is None for s in roots)
    assert len({s.context.trace_id for s in roots}) == len(roots)
    assert all(s.status.status_code != StatusCode.ERROR for s in roots)
    told = "".join(s.to_json() for s in spans)
    assert site.public_id not in told


@pytest.mark.parametrize("how", ["cut", "silent"])
async def test_a_pass_that_failed_is_not_shown_as_a_good_one(
    real_commits: None,
    span_exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """The real read waits: its connection is cut, or nothing comes for READ_SECONDS."""
    await _committed_site()
    monkeypatch.setattr(website_keys_job, "PASS_SECONDS", 0.05)
    if how == "silent":
        monkeypatch.setattr(site_auth, "READ_SECONDS", 0.5)
    cut = "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
    cut += " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    async with get_db_context() as holder:
        await holder.execute(text("LOCK TABLE apps IN ACCESS EXCLUSIVE MODE"))
        task = website_keys_job.start_website_keys()
        for _ in range(4):
            await asyncio.sleep(0.4)
            if how == "cut":
                await holder.execute(text(cut))
        await website_keys_job.stop_website_keys(task)
    assert "could not be read" in caplog.text, "control: the pass failed"
    spans = span_exporter.get_finished_spans()
    roots = [s for s in spans if s.name == "Jobs.website_keys"]
    first = min(roots, key=lambda s: s.start_time or 0)
    trace = [s for s in spans if s.context.trace_id == first.context.trace_id]
    seen = {s.name: s.status.status_code.name for s in trace}
    assert first.status.status_code == StatusCode.ERROR, seen


async def test_a_stop_in_the_middle_of_a_pass_is_no_failure(
    real_commits: None,
    span_exporter: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _committed_site()
    monkeypatch.setattr(website_keys_job, "PASS_SECONDS", 0)
    async with get_db_context() as holder:
        await holder.execute(text("LOCK TABLE apps IN ACCESS EXCLUSIVE MODE"))
        task = website_keys_job.start_website_keys()
        await asyncio.sleep(0.5)
        await asyncio.wait_for(website_keys_job.stop_website_keys(task), 5)
    assert task.cancelled()
    assert "could not be read" not in caplog.text
    roots = [
        s for s in span_exporter.get_finished_spans() if s.name == "Jobs.website_keys"
    ]
    assert [s.status.status_code for s in roots] == [StatusCode.UNSET]
    assert "Checked out connections: 0" in async_engine.pool.status()


# ── the real process ──


def test_a_create_whose_browser_hangs_up_is_known(
    real_commits: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hung up at any moment of the request: whatever website was made is known."""
    waits = [n * 0.004 for n in range(30)] + [1.0]
    with _served(monkeypatch, "") as server, _signed_in(server) as browser:
        for n, wait in enumerate(waits):
            body = f"name=Site&app_id=made{n}&kind=web&allowed_hosts=www.example.com"
            head = (
                f"POST /apps/ HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}"
                "\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                f"X-Forwarded-For: 192.0.2.{n + 1}\r\n"
                f"Cookie: {browser.headers['cookie']}\r\n\r\n{body}"
            )
            with socket.create_connection(("127.0.0.1", server.port), 10) as conn:
                conn.sendall(head.encode())
                time.sleep(wait)
            time.sleep(0.5)
            rows = _sql(
                f"SELECT project_id, public_id FROM apps WHERE app_id = 'made{n}'"
            )
            for row in rows:
                monkeypatch.setattr(
                    "tests.test_adversarial_website_keys.PROJECT", row["project_id"]
                )
                assert not _process_believes(server, KEY), "control"
                assert _process_believes(server, row["public_id"]), f"after {wait} s"
        assert rows, "control: the one that waited was made"


@pytest.mark.parametrize("collector", ["off", "silent", "refusing"])
def test_the_job_goes_on_whatever_the_collector_does(
    real_commits: None, monkeypatch: pytest.MonkeyPatch, collector: str
) -> None:
    _insert_site()
    with socket.socket() as sink:
        sink.bind(("127.0.0.1", 0))
        if collector == "silent":
            sink.listen(50)
        env = {
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{sink.getsockname()[1]}",
            "OTEL_BSP_MAX_QUEUE_SIZE": "20",
            "OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "10",
        }
        first = _FAST.format(read=5, every=0.02)
        with _served(monkeypatch, first, {} if collector == "off" else env) as server:
            assert _process_believes(server, KEY)
            time.sleep(8)
            _sql(f"UPDATE apps SET public_id = '{NEW_KEY}'")
            assert _until(lambda: _process_believes(server, NEW_KEY), 10)
            assert not _process_believes(server, KEY)
            with _signed_in(server) as browser:
                assert browser.post(PATH).status_code == 200
            assert _until(lambda: not _process_believes(server, NEW_KEY), 5)
            started = time.monotonic()
            server.process.send_signal(signal.SIGTERM)
            server.process.wait(60)
            seconds = time.monotonic() - started
            log = server.log
    assert seconds < process.STOP_GRACE_SECONDS
    assert "Database connections closed" in log
    assert KEY not in log
    assert NEW_KEY not in log
