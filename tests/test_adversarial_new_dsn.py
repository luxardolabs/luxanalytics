"""Attacks on the replacement of a website's DSN (POST /apps/{app_id}/dsn): what the holder of the
replaced key can still do, races, odd ids, and what the answer and the panel give away."""

import asyncio
import base64
import json
import logging
from html.parser import HTMLParser
from urllib.parse import quote
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import Request
from httpx import AsyncClient, Response
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import site_auth
from app.core.site_sender import budget_address, know_key
from app.db.database import AsyncSessionLocal
from app.db.soft_delete import INCLUDE_DELETED
from app.jobs import website_keys_job
from app.models.app_model import App
from app.models.enum_model import AppKind

pytestmark = pytest.mark.db

PATH = "/apps/www/dsn"
ORIGIN = "https://www.example.com"
# The address dashboard_client signs in from.
OPERATOR = "198.51.100.240"
ATTACKER = "203.0.113.66"
SITE_SERVER = "203.0.113.10"
# Past RATE_LIMIT_REQUESTS (100 a minute).
MANY = 130


def _website(app_id: str = "www", project_id: str = "7000000000000021") -> App:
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


def _basic(key: str) -> str:
    return "Basic " + base64.b64encode(f"{key}:".encode()).decode()


async def _post(
    client: AsyncClient,
    site: App,
    key: str | None,
    *,
    sender: str = SITE_SERVER,
    visitor: str = "203.0.113.77",
) -> Response:
    """One visit, sent from `sender` for `visitor`."""
    headers = {"Origin": ORIGIN, "X-Forwarded-For": sender}
    if key is not None:
        headers |= {"Authorization": _basic(key), "X-Visitor-Address": visitor}
    view = {
        "id": uuid4().hex,
        "type": "view",
        "view_id": uuid4().hex,
        "timestamp": "2026-12-26T12:00:00.000Z",
        "path": "/about",
    }
    return await client.post(
        f"/api/v2/web/{site.project_id}/events",
        json={
            "visitor_id": uuid4().hex,
            "session_id": uuid4().hex,
            "events": [view],
        },
        headers=headers,
    )


async def _never_judged(
    client: AsyncClient, site: App, key: str, visitor: str, suffix: str, body: bytes
) -> int:
    """A post under the website's prefix that is answered before the endpoint judges its key."""
    headers = {
        "Authorization": _basic(key),
        "X-Visitor-Address": visitor,
        "X-Forwarded-For": ATTACKER,
    }
    if body:
        headers["Content-Encoding"] = "deflate"
    response = await client.post(
        f"/api/v2/web/{site.project_id}/{suffix}", content=body, headers=headers
    )
    return response.status_code


# A path with no route, and a body the endpoint is never reached with.
UNJUDGED = pytest.mark.parametrize(
    ("suffix", "body"),
    [("nothing", b""), ("events", b"not deflate")],
    ids=["no-route", "bad-deflate"],
)


async def _replace(client: AsyncClient, db: AsyncSession, site: App) -> tuple[str, str]:
    before = site.public_id
    assert (await client.post(PATH)).status_code == 200
    await db.refresh(site)
    assert site.public_id != before
    return before, site.public_id


# ── what the holder of the replaced key can still do ──


@UNJUDGED
async def test_the_replaced_key_buys_no_request_budget(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, suffix: str, body: bytes
) -> None:
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204
    before, _ = await _replace(dashboard_client, db, site)
    codes = [
        await _never_judged(
            dashboard_client, site, before, f"198.51.100.{n}", suffix, body
        )
        for n in range(MANY)
    ]
    assert codes[-1] == 429, f"one address made {MANY} requests, answered {set(codes)}"


@UNJUDGED
async def test_control_a_key_never_right_buys_no_request_budget(
    dashboard_client: AsyncClient, site: App, suffix: str, body: bytes
) -> None:
    codes = [
        await _never_judged(
            dashboard_client, site, "no_such_key", f"198.51.100.{n}", suffix, body
        )
        for n in range(MANY)
    ]
    assert codes[-1] == 429


async def test_the_replaced_key_cannot_lock_the_operator_out(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204
    before, _ = await _replace(dashboard_client, db, site)
    for _n in range(MANY):
        await _never_judged(dashboard_client, site, before, OPERATOR, "nothing", b"")
    page = await dashboard_client.get(
        "/apps/www/detail", headers={"X-Forwarded-For": OPERATOR}
    )
    assert page.status_code == 200, page.text[:200]


async def test_control_a_key_never_right_locks_nobody_out(
    dashboard_client: AsyncClient, site: App
) -> None:
    for _n in range(MANY):
        await _never_judged(
            dashboard_client, site, "no_such_key", OPERATOR, "nothing", b""
        )
    page = await dashboard_client.get(
        "/apps/www/detail", headers={"X-Forwarded-For": OPERATOR}
    )
    assert page.status_code == 200, page.text[:200]


def _believed(site: App, key: str) -> bool:
    """Whether the request limit counts a post with that key by the address it names."""
    headers = {"authorization": _basic(key), "x-visitor-address": "203.0.113.77"}
    raw = [(name.encode(), value.encode()) for name, value in headers.items()]
    scope = {"type": "http", "headers": raw, "client": ("127.0.0.1", 1)}
    return budget_address(Request(scope), site.project_id) == "203.0.113.77"


async def test_the_replaced_key_is_believed_by_no_other_process(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second process still knows the key the first replaced, until it reads the keys again."""
    before, after = await _replace(dashboard_client, db, site)
    know_key(site.project_id, before)
    assert _believed(site, before)
    monkeypatch.setattr(website_keys_job, "PASS_SECONDS", 0)
    task = website_keys_job.start_website_keys()
    async with asyncio.timeout(10):
        while _believed(site, before):
            await asyncio.sleep(0.01)
    await website_keys_job.stop_website_keys(task)
    assert _believed(site, after)
    codes = [
        await _never_judged(
            dashboard_client, site, before, f"198.51.100.{n}", "nothing", b""
        )
        for n in range(MANY)
    ]
    assert codes[-1] == 429, f"answered {set(codes)}"


@pytest.mark.parametrize("off", ["deactivated", "deleted"])
async def test_the_key_of_a_website_that_is_off_buys_no_request_budget(
    dashboard_client: AsyncClient, site: App, off: str
) -> None:
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204
    if off == "deleted":
        answer = await dashboard_client.delete("/apps/www")
    else:
        answer = await dashboard_client.put("/apps/www", data={"name": "Site"})
    assert answer.status_code == 200
    codes = [
        await _never_judged(
            dashboard_client, site, site.public_id, f"198.51.100.{n}", "nothing", b""
        )
        for n in range(MANY)
    ]
    assert codes[-1] == 429


async def test_a_database_that_is_away_leaves_the_keys_known(
    dashboard_client: AsyncClient,
    site: App,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204

    async def away() -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(site_auth, "know_websites", away)
    await site_auth.know_websites_again()
    assert "could not be read" in caplog.text
    assert _believed(site, site.public_id)


async def test_control_once_the_endpoint_refused_it_the_key_is_forgotten(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204
    before, _ = await _replace(dashboard_client, db, site)
    refused = await _post(dashboard_client, site, before, sender=ATTACKER)
    assert refused.status_code == 401
    codes = [
        await _never_judged(
            dashboard_client, site, before, f"198.51.100.{n}", "nothing", b""
        )
        for n in range(MANY)
    ]
    assert codes[-1] == 429


async def test_the_replaced_key_opens_no_route(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    before, after = await _replace(dashboard_client, db, site)
    event = {"events": [{"name": "x", "timestamp": "2026-12-26T12:00:00Z"}]}
    for key in (before, after):
        for path in (
            "/api/v1/events/public",
            f"/api/v1/events/{site.project_id}",
            "/api/v2/events/public",
            f"/api/v2/events/{site.project_id}",
        ):
            answer = await dashboard_client.post(
                path, json=event, headers={"Authorization": _basic(key)}
            )
            assert answer.status_code == 401, (path, answer.text)
    assert (await _post(dashboard_client, site, before)).status_code == 401


# ── the site itself, after the replacement ──


async def test_the_new_key_counts_visits_as_soon_as_the_site_has_it(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    """Until its settings change, the site's server sends its visitors' posts with the old key."""
    assert (await _post(dashboard_client, site, site.public_id)).status_code == 204
    before, after = await _replace(dashboard_client, db, site)
    for n in range(MANY):
        await _post(dashboard_client, site, before, visitor=f"198.51.100.{n}")
    answer = await _post(dashboard_client, site, after, visitor="192.0.2.44")
    assert answer.status_code == 204, answer.text


async def test_control_the_new_key_works_at_once_on_a_quiet_site(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    _, after = await _replace(dashboard_client, db, site)
    assert (await _post(dashboard_client, site, after)).status_code == 204


async def test_a_site_behind_its_proxy_goes_on(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _replace(dashboard_client, db, site)
    assert (await _post(dashboard_client, site, None)).status_code == 204


# ── who can replace it ──


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Referer": "https://evil.example/"},
    ],
    ids=["origin", "null", "fetch-site", "referer"],
)
async def test_another_site_cannot_replace_it(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    headers: dict[str, str],
) -> None:
    before = site.public_id
    answer = await dashboard_client.post(PATH, headers=headers)
    assert answer.status_code == 403
    await db.refresh(site)
    assert site.public_id == before


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "OPTIONS"])
async def test_no_other_method_replaces_it(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, method: str
) -> None:
    before = site.public_id
    await dashboard_client.request(method, PATH)
    await db.refresh(site)
    assert (site.public_id, site.deleted_at) == (before, None)


@pytest.mark.parametrize(
    "authorization", ["key", "none"], ids=["the-key-itself", "nothing"]
)
async def test_the_key_is_no_sign_in(
    client: AsyncClient, db: AsyncSession, site: App, authorization: str
) -> None:
    before = site.public_id
    headers = {"HX-Request": "true"}
    if authorization == "key":
        headers["Authorization"] = _basic(before)
    answer = await client.post(PATH, headers=headers)
    assert answer.status_code == 401
    await db.refresh(site)
    assert site.public_id == before


# ── where the keys go ──


async def test_the_keys_are_in_no_header_log_or_span(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    caplog: pytest.LogCaptureFixture,
    span_exporter: InMemorySpanExporter,
) -> None:
    before = site.public_id
    with caplog.at_level(logging.DEBUG):
        answer = await dashboard_client.post(PATH)
        assert answer.status_code == 200
        await db.refresh(site)
        after = site.public_id
        assert (await _post(dashboard_client, site, before)).status_code == 401
        assert (await _post(dashboard_client, site, after)).status_code == 204
    assert answer.headers["cache-control"] == "no-store"
    told = {
        "headers": str(answer.headers.multi_items()),
        "logs": str([vars(r) for r in caplog.records]),
        "spans": str([s.to_json() for s in span_exporter.get_finished_spans()]),
    }
    assert "Website DSN replaced" in told["logs"]
    assert "new_dsn" in told["spans"]
    for place, text in told.items():
        for key in (before, after):
            assert key not in text, place
            assert _basic(key) not in text, place


# ── odd rows ──


@pytest.mark.parametrize(
    "app_id", ["a/b", "a%2Fb", "caf\u00e9", "x/dsn", "a b?c#d", "nl\n", "w/", "\u202e"]
)
async def test_an_odd_app_id_replaces_its_own_key(
    dashboard_client: AsyncClient, db: AsyncSession, app_id: str
) -> None:
    odd = _website(app_id, "7000000000000031")
    near = _website(app_id.rstrip("/\n") + "z", "7000000000000032")
    neighbours = [near]
    for n, other in enumerate(("a", "x", "w", "nl", "a/b", "")):
        if other != app_id:
            neighbours.append(_website(other, f"700000000000004{n}"))
    db.add_all([odd, *neighbours])
    await db.flush()
    before = odd.public_id
    kept = [row.public_id for row in neighbours]
    path = f"/apps/{quote(app_id, safe='')}/dsn"
    panel = await dashboard_client.get(path.removesuffix("dsn") + "detail")
    assert f'hx-post="{path}"' in panel.text
    answer = await dashboard_client.post(path)
    assert answer.status_code == 200
    await db.refresh(odd)
    assert odd.public_id != before
    assert odd.public_id in answer.text
    for row in neighbours:
        await db.refresh(row)
    assert [row.public_id for row in neighbours] == kept


@pytest.mark.parametrize("path", ["/apps//dsn", "/apps/nobody/dsn", "/apps/%00/dsn"])
async def test_no_such_app_is_no_error_of_ours(
    dashboard_client: AsyncClient, db: AsyncSession, site: App, path: str
) -> None:
    before = site.public_id
    assert (await dashboard_client.post(path)).status_code in (404, 422)
    await db.refresh(site)
    assert site.public_id == before


async def test_a_deleted_website_keeps_its_key(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    before = site.public_id
    assert (await dashboard_client.delete("/apps/www")).status_code == 200
    assert (await dashboard_client.post(PATH)).status_code == 404
    row = await db.execute(
        select(App.public_id)
        .where(App.app_id == "www")
        .execution_options(**{INCLUDE_DELETED: True})
    )
    assert row.scalar_one() == before


async def test_an_inactive_website_stays_inactive(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    site.is_active = False
    await db.flush()
    before, after = await _replace(dashboard_client, db, site)
    assert site.is_active is False
    for key in (before, after):
        assert (await _post(dashboard_client, site, key)).status_code == 404


async def test_a_name_cannot_break_the_answer(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    site.name = "</script><img src=x onerror=alert(1)>'\"\r\nX-Evil: 1 \U0001f600"
    await db.flush()
    answer = await dashboard_client.post(PATH)
    assert answer.status_code == 200
    assert "x-evil" not in answer.headers
    assert site.name in json.loads(answer.headers["hx-trigger"])["showtoast"]["message"]
    assert "<img src=x" not in answer.text


# ── the panel ──


class _Panel(HTMLParser):
    """The elements that post, each with the elements it stands in."""

    def __init__(self) -> None:
        super().__init__()
        self.inside: list[str] = []
        self.posts: list[tuple[str | None, list[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("details", "summary"):
            self.inside.append(tag)
        named = dict(attrs)
        if "hx-post" in named:
            self.posts.append((named["hx-post"], list(self.inside)))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("details", "summary"):
            assert self.inside.pop() == tag


async def test_one_press_replaces_nothing(
    dashboard_client: AsyncClient, site: App
) -> None:
    for answer in (
        await dashboard_client.get("/apps/www/detail"),
        await dashboard_client.post(PATH),
    ):
        panel = _Panel()
        panel.feed(answer.text)
        assert panel.posts == [(PATH, ["details"])]


# ── races, on real commits ──


async def _committed_site() -> App:
    async with AsyncSessionLocal() as session:
        app = _website()
        session.add(app)
        await session.commit()
        return app


async def _now(app: App) -> App:
    async with AsyncSessionLocal() as session:
        row = await session.execute(
            select(App)
            .where(App.id == app.id)
            .execution_options(**{INCLUDE_DELETED: True})
        )
        return row.scalar_one()


async def test_the_answer_comes_after_the_commit(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    app = await _committed_site()
    for _ in range(5):
        answer = await dashboard_client.post(PATH)
        assert (await _now(app)).public_id in answer.text


async def test_it_races_an_edit_and_a_second_replacement(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    app = await _committed_site()
    for n in range(8):
        edit = {"name": f"Site {n}", "allowed_hosts": f"h{n}.example.com"}
        first, saved, second = await asyncio.gather(
            dashboard_client.post(PATH),
            dashboard_client.put("/apps/www", data=edit),
            dashboard_client.post(PATH),
        )
        assert [r.status_code for r in (first, saved, second)] == [200] * 3
        row = await _now(app)
        assert (row.name, row.allowed_hosts) == (f"Site {n}", [f"h{n}.example.com"])
        assert row.is_active is False  # the form left Active unticked
        assert row.public_id in first.text or row.public_id in second.text


async def test_it_races_a_delete(
    real_commits: None, dashboard_client: AsyncClient
) -> None:
    app = await _committed_site()
    replaced, deleted = await asyncio.gather(
        dashboard_client.post(PATH), dashboard_client.delete("/apps/www")
    )
    assert deleted.status_code == 200
    assert replaced.status_code in (200, 404)
    row = await _now(app)
    assert row.deleted_at is not None
    if replaced.status_code == 404:
        assert row.public_id == app.public_id
