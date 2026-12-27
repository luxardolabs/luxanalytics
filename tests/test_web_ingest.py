"""POST /api/v2/web/{project_id}/events: a website's page views, posted by the beacon through the
site's own domain, stored as ordinary events without what a page must not give away."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import maxminddb
import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.geoip import NOWHERE, locate
from app.jobs.retention_job import run_pass
from app.models.app_model import App
from app.models.daily_total_model import DailyTotal
from app.models.device_model import Device
from app.models.enum_model import AppKind
from app.models.event_model import Event

pytestmark = pytest.mark.db

PROJECT = "7000000000000001"
ORIGIN = "https://www.example.com"
SAFARI = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1"
)
GOOGLEBOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
VISITOR = "a" * 32
SESSION = "b" * 32
VIEW = "c" * 32


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id="website_public_id_123456789",
        project_id=PROJECT,
        app_id="www",
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


def _event(**fields: Any) -> dict[str, Any]:
    return {
        "id": uuid4().hex,
        "type": "view",
        "view_id": VIEW,
        "timestamp": "2026-12-26T12:00:00.000Z",
        "path": "/about",
        **fields,
    }


async def _post(
    client: AsyncClient,
    *events: dict[str, Any],
    origin: str | None = ORIGIN,
    user_agent: str = SAFARI,
    project: str = PROJECT,
    **batch: Any,
) -> Response:
    headers = {"User-Agent": user_agent, **({"Origin": origin} if origin else {})}
    return await client.post(
        f"/api/v2/web/{project}/events",
        json={
            "visitor_id": VISITOR,
            "visitor_kept": True,
            "session_id": SESSION,
            "screen_resolution": "390x844",
            "locale": "en-US",
            "timezone": "America/New_York",
            "events": list(events),
            **batch,
        },
        headers=headers,
    )


async def _stored(db: AsyncSession) -> list[Event]:
    return list((await db.execute(select(Event).order_by(Event.name))).scalars())


async def test_a_page_view_is_stored_as_a_screen_view(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    response = await _post(
        client, _event(referrer_host="News.Example.org", utm_source="newsletter")
    )
    assert (response.status_code, response.content) == (204, b"")

    [event] = await _stored(db)
    assert (event.app_id, event.name) == ("www", "screen_viewed")
    assert (event.platform, event.device_id) == ("web", VISITOR)
    assert (event.session_id, event.user_id) == (SESSION, None)
    assert (event.device_type, event.os_version) == ("Mobile", "iOS 18.1")
    assert event.properties == {
        "platform": "web",
        "host": "www.example.com",
        "screen": "/about",
        "view_id": VIEW,
        "browser": "Mobile Safari",
        "browser_version": "18",
        "os": "iOS",
        "referrer_host": "news.example.org",
        "utm_source": "newsletter",
    }
    [visitor] = (await db.execute(select(Device))).scalars()
    assert (visitor.device_id, visitor.platform) == (VISITOR, "web")


async def test_leaving_a_page_stores_its_timings(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    timings = {"visible_ms": 1234.6, "load_ms": 800, "lcp_ms": 612.2, "cls": 0.012345}
    response = await _post(client, _event(type="leave", **timings))
    assert response.status_code == 204
    [event] = await _stored(db)
    assert event.name == "page_left"
    assert event.properties is not None
    assert {k: event.properties.get(k) for k in ("ttfb_ms", *timings)} == {
        "ttfb_ms": None,
        "visible_ms": "1235",
        "load_ms": "800",
        "lcp_ms": "612",
        "cls": "0.0123",
    }


@pytest.mark.parametrize(
    ("sent", "name", "stored"),
    [
        (
            {"type": "link", "link_host": "Apps.Apple.com", "label": "App Store"},
            "link_clicked",
            {"link_host": "apps.apple.com", "label": "App Store"},
        ),
        (
            {"type": "download", "file": "/files/guide.pdf?token=s3cret"},
            "file_downloaded",
            {"file": "/files/guide.pdf"},
        ),
        (
            {"type": "form", "label": "Newsletter"},
            "form_submitted",
            {"label": "Newsletter"},
        ),
        (
            {"type": "action", "label": "Signed up"},
            "action_performed",
            {"label": "Signed up"},
        ),
        (
            {"type": "rage_click", "element": "button"},
            "rage_clicked",
            {"element": "button"},
        ),
        (
            {"type": "error", "error_type": "TypeError", "file": "/app.js", "line": 12},
            "script_failed",
            {"error_type": "TypeError", "file": "/app.js", "line": "12"},
        ),
        ({"status": 404}, "screen_viewed", {"status": "404"}),
        (
            {"type": "leave", "scroll_pct": 87.4, "fcp_ms": 301.2},
            "page_left",
            {"scroll_pct": "87", "fcp_ms": "301"},
        ),
    ],
)
async def test_what_happened_on_a_page_is_stored(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    sent: dict[str, Any],
    name: str,
    stored: dict[str, str],
) -> None:
    response = await _post(client, _event(**sent), beacon_version=1)
    assert response.status_code == 204
    [event] = await _stored(db)
    assert event.name == name
    assert event.properties is not None
    expected = {"host": "www.example.com", "beacon_version": "1", "view_id": VIEW}
    assert (expected | stored).items() <= event.properties.items()


@pytest.mark.parametrize(
    "sent",
    [
        {"type": "link", "link_host": "https://bank.example/private?s3cret"},
        {"type": "error", "message": "s3cret"},
        {"type": "form", "email": "s3cret"},
        {"status": 0},
        {"type": "leave", "scroll_pct": 900},
    ],
)
async def test_what_should_not_be_kept_is_left_out_and_the_event_stored(
    client: AsyncClient, db: AsyncSession, site: App, sent: dict[str, Any]
) -> None:
    assert (await _post(client, _event(**sent))).status_code == 204
    [event] = await _stored(db)
    assert event.properties is not None
    assert set(event.properties) == {
        "platform",
        "host",
        "screen",
        "view_id",
        "browser",
        "browser_version",
        "os",
    }


async def test_an_action_without_a_name_is_refused(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    assert (await _post(client, _event(type="action"))).status_code == 422
    assert await _stored(db) == []


async def test_a_timing_that_is_no_timing_is_left_out_and_the_event_kept(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    response = await _post(
        client, _event(type="leave", visible_ms=-5, load_ms=10**12, lcp_ms="soon")
    )
    assert response.status_code == 204
    [event] = await _stored(db)
    assert event.properties is not None
    assert not {"visible_ms", "load_ms", "lcp_ms"} & set(event.properties)


async def test_a_query_string_a_fragment_and_a_full_referrer_are_never_stored(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _post(
        client,
        _event(path="/reset?token=s3cret", referrer_host="https://x.org/?q=s3cret"),
        _event(path="/page#s3cret"),
    )
    stored = await _stored(db)
    assert {(e.properties or {})["screen"] for e in stored} == {"/reset", "/page"}
    assert "s3cret" not in str([e.properties for e in stored])


async def test_the_visitors_address_is_neither_stored_nor_logged(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = "203.0.113.77"
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    client.headers["X-Forwarded-For"] = address
    with caplog.at_level(logging.INFO):
        assert (await _post(client, _event())).status_code == 204
    [event] = await _stored(db)
    [visitor] = (await db.execute(select(Device))).scalars()
    kept = [
        str(getattr(row, column.name))
        for row in (event, visitor)
        for column in row.__table__.columns
    ]
    assert address not in " ".join(kept)
    assert address not in " ".join(str(vars(record)) for record in caplog.records)


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "https://evil.example",
        "https://www.example.com.evil.example",
        "http://[bad",
    ],
)
async def test_a_page_of_another_host_is_refused(
    client: AsyncClient, db: AsyncSession, site: App, origin: str | None
) -> None:
    assert (await _post(client, _event(), origin=origin)).status_code == 403
    assert await _stored(db) == []


async def test_a_project_that_is_not_an_active_website_is_unknown(
    client: AsyncClient, db: AsyncSession, site: App, sample_app: App
) -> None:
    assert (await _post(client, _event(), project="0")).status_code == 404
    assert (await _post(client, _event(), project="%00")).status_code == 404
    mobile = await _post(client, _event(), project=sample_app.project_id)
    assert mobile.status_code == 404
    site.is_active = False
    await db.flush()
    assert (await _post(client, _event())).status_code == 404
    assert await _stored(db) == []


@pytest.mark.parametrize(
    "user_agent",
    [
        GOOGLEBOT,
        "curl/8.1",
        "GPTBot/1.1",
        "",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "HeadlessChrome/140.0.0.0 Safari/537.36",
        SAFARI + " x" * 1000,
    ],
)
async def test_what_is_not_a_persons_browser_is_dropped_without_saying_so(
    client: AsyncClient, db: AsyncSession, site: App, user_agent: str
) -> None:
    assert (await _post(client, _event(), user_agent=user_agent)).status_code == 204
    assert await _stored(db) == []


async def test_an_event_sent_twice_is_stored_once(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    event = _event()
    await _post(client, event)
    await _post(client, event)
    assert len(await _stored(db)) == 1


@pytest.mark.parametrize(
    "broken",
    [
        {"path": "about"},
        {"path": "?token=x"},
        {"type": "click"},
        {"view_id": "short"},
        {"timestamp": "yesterday"},
        {"path": "/a\x00b"},
    ],
)
async def test_a_malformed_event_is_a_client_error(
    client: AsyncClient, db: AsyncSession, site: App, broken: dict[str, Any]
) -> None:
    assert (await _post(client, _event(**broken))).status_code == 422
    assert await _stored(db) == []


async def test_a_batch_is_bounded(client: AsyncClient, site: App) -> None:
    assert (await _post(client, *(_event() for _ in range(21)))).status_code == 422


class _CityFile:
    def __init__(self, found: object) -> None:
        self.found = found

    def get(self, address: str) -> object:
        if address == "unknown":
            raise ValueError("not an address")
        return self.found


@pytest.fixture
def city_file(monkeypatch: pytest.MonkeyPatch) -> _CityFile:
    file = _CityFile(
        {
            "country": {"iso_code": "US"},
            "subdivisions": [{"names": {"en": "Georgia"}}],
            "city": {"names": {"en": "Atlanta"}},
        }
    )
    # A path of its own: the app opens each file once per process.
    monkeypatch.setattr(settings, "GEOIP_DB_PATH", f"/geo/{uuid4()}.mmdb")
    monkeypatch.setattr(maxminddb, "open_database", lambda path, mode: file)
    return file


async def test_a_view_carries_the_place_its_address_is_in(
    client: AsyncClient, db: AsyncSession, site: App, city_file: _CityFile
) -> None:
    await _post(client, _event())
    [event] = await _stored(db)
    assert event.properties is not None
    place = tuple(event.properties[k] for k in ("country", "region", "city"))
    assert place == ("US", "Georgia", "Atlanta")


@pytest.mark.parametrize(
    "found", [None, [], {}, {"country": 1, "subdivisions": [], "city": {"names": 2}}]
)
def test_an_incomplete_record_is_no_location(
    city_file: _CityFile, found: object
) -> None:
    city_file.found = found
    assert locate("203.0.113.1") == NOWHERE
    assert locate("unknown") == NOWHERE


def test_a_missing_or_broken_file_is_no_location(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    broken = tmp_path / "broken.mmdb"
    broken.write_bytes(b"not a database")
    for path in (None, str(tmp_path / "absent.mmdb"), str(broken)):
        monkeypatch.setattr(settings, "GEOIP_DB_PATH", path)
        assert locate("203.0.113.1") == NOWHERE


@pytest.mark.parametrize(("kept", "stored"), [(True, ["/invite/alice"]), (False, [])])
async def test_a_browser_that_keeps_no_id_leaves_no_path_in_the_totals(
    client: AsyncClient,
    db: AsyncSession,
    site: App,
    monkeypatch: pytest.MonkeyPatch,
    kept: bool,
    stored: list[str],
) -> None:
    """One person opening a private link three times has three ids there."""
    monkeypatch.setattr(settings, "EVENT_RETENTION_DAYS", 30)
    for n in range(3):
        event = _event(id=f"event-{n:04}", path="/invite/alice")
        sent = await _post(
            client, event, visitor_id=f"visitor-{n:04}", visitor_kept=kept
        )
        assert sent.status_code == 204

    assert await run_pass(datetime.now(UTC) + timedelta(days=60)) == 3

    [total] = (await db.execute(select(DailyTotal))).scalars()
    assert [s["screen"] for s in total.screens] == stored
