"""The Web page and a website's Journey page: figures made from what the beacon sends."""

import html
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import visit_crud
from app.crud.web_crud import PAGES_SHOWN
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.schemas.web_analytics_schema import NO_REFERRER
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import counts, last_hours

pytestmark = pytest.mark.db

SITE = "www"
PROJECT = "7000000000000001"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
START = datetime.now(UTC) - timedelta(hours=2)


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id="website_public_id_123456789",
        project_id=PROJECT,
        app_id=SITE,
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


async def _store(
    db: AsyncSession,
    name: str,
    path: str,
    *,
    visitor: str = "ann",
    visit: str | None = "visit-1",
    at: datetime | None = None,
    after: int = 0,
    app_id: str = SITE,
    device_type: str = "Desktop",
    **properties: Any,
) -> None:
    moment = (at or START) + timedelta(seconds=after)
    event_id = uuid4()
    await db.execute(
        insert(Event).values(
            id=event_id,
            app_id=app_id,
            name=name,
            timestamp=moment,
            received_at=moment,
            session_id=visit,
            device_id=visitor,
            device_type=device_type,
            platform="web",
            properties={"screen": path, "view_id": uuid4().hex, **properties},
        )
    )
    if app_id == SITE:
        await visit_crud.merge(db, app_id, [event_id])


async def _view(db: AsyncSession, path: str, **event: Any) -> None:
    await _store(db, "screen_viewed", path, **event)


async def _leave(db: AsyncSession, path: str, **event: Any) -> None:
    await _store(db, "page_left", path, **event)


# ── visitors and visits ──


async def test_visits_visitors_and_bounces(db: AsyncSession, site: App) -> None:
    await _view(db, "/", visitor="ann", visit="a1")
    await _view(db, "/about", visitor="ann", visit="a1", after=10)
    await _view(db, "/", visitor="bob", visit="b1")
    await _view(db, "/", visitor="bob", visit="other-app", app_id="phone")

    summary = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))

    assert (summary.views, summary.visitors, summary.visits) == (3, 2, 2)
    assert (summary.bounces, summary.bounce_rate) == (1, 50.0)
    assert summary.views_per_visit == 1.5


async def test_a_visitor_returns_by_an_earlier_visit_wherever_it_was(
    db: AsyncSession, site: App
) -> None:
    long_ago = START - timedelta(days=30)
    await _view(db, "/", visitor="before", visit="v1", at=long_ago)
    await _view(db, "/", visitor="before", visit="v2")
    await _view(db, "/", visitor="within", visit="w1")
    await _view(db, "/", visitor="within", visit="w2", after=60)
    await _view(db, "/", visitor="once", visit="o1")
    await _view(db, "/x", visitor="once", visit="o1", after=60)
    await _view(db, "/", visitor="once", visit="elsewhere", app_id="phone")
    await _view(db, "/", visitor="gone", visit="g1", at=long_ago)
    await _view(db, "/", visitor="gone", visit="g2", at=long_ago)

    day = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24))
    ever = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 0))

    assert (day.visitors, day.returning) == (3, 2)
    assert (ever.visitors, ever.returning) == (4, 3)


async def test_a_browser_that_keeps_no_id_adds_views_and_no_visit(
    db: AsyncSession, site: App
) -> None:
    await _view(db, "/", visitor="ann", visit="a1", referrer_host="news.example")
    for page in range(3):
        await _view(
            db,
            "/",
            visitor=f"new-{page}",
            visit=f"new-{page}",
            visitor_not_kept="true",
            referrer_host="other.example",
        )
    web = WebAnalyticsCoreService(db)

    summary = await web.summary(last_hours(SITE, 24))
    [page_row] = await web.pages(last_hours(SITE, 24))

    assert (summary.views, summary.unkept_views) == (4, 3)
    assert (summary.visitors, summary.visits, summary.returning) == (1, 1, 0)
    assert (page_row["views"], page_row["visitors"]) == (4, 1)
    assert counts((await web.visits_by(last_hours(SITE, 24)))["referrer"]) == [
        ("news.example", 1)
    ]


# ── where visits come from, and where they begin and end ──


async def test_a_visit_counts_once_by_how_it_arrived(
    db: AsyncSession, site: App
) -> None:
    await _view(
        db,
        "/landing",
        visit="a1",
        referrer_host="news.example",
        utm_source="mail",
        utm_campaign="june",
        country="DE",
        region="Berlin",
        city="Berlin",
        browser="Firefox",
        os="Linux",
    )
    # Back from a payment page: the visit's referrer is still the first one.
    await _view(db, "/thanks", visit="a1", after=20, referrer_host="pay.example")
    await _view(db, "/", visitor="bob", visit="b1", country="DE", device_type="Mobile")

    visits = await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24))

    assert counts(visits["entry"]) == [("/", 1), ("/landing", 1)]
    assert counts(visits["exit"]) == [("/", 1), ("/thanks", 1)]
    assert counts(visits["referrer"]) == [(NO_REFERRER, 1), ("news.example", 1)]
    assert counts(visits["campaign"]) == [("mail / june", 1)]
    assert counts(visits["country"]) == [("DE", 2)]
    assert counts(visits["city"]) == [("Berlin, Berlin, DE", 1)]
    assert counts(visits["browser"]) == [("Firefox", 1)]
    assert counts(visits["os"]) == [("Linux", 1)]
    assert counts(visits["device_type"]) == [("Desktop", 1), ("Mobile", 1)]


async def test_a_batch_that_arrives_late_keeps_the_order_of_its_visit(
    db: AsyncSession, site: App
) -> None:
    moment = START
    for path, seconds in (("/third", 30), ("/first", 0), ("/second", 15)):
        await db.execute(
            insert(Event).values(
                id=uuid4(),
                app_id=SITE,
                name="screen_viewed",
                timestamp=moment + timedelta(seconds=seconds),
                received_at=moment,
                session_id="late",
                device_id="ann",
                properties={"screen": path},
            )
        )
    await visit_crud.merge(db, SITE, None)
    visits = await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24))
    assert (counts(visits["entry"]), counts(visits["exit"])) == (
        [("/first", 1)],
        [("/third", 1)],
    )


# ── time and timing ──


async def test_a_page_hidden_twice_is_one_page_view_of_both_stretches(
    db: AsyncSession, site: App
) -> None:
    await _view(db, "/", view_id="v1")
    await _leave(db, "/", view_id="v1", visible_ms="4000", lcp_ms="900", cls="0.01")
    await _leave(db, "/", view_id="v1", visible_ms="6000", lcp_ms="900", cls="0.2")
    web = WebAnalyticsCoreService(db)

    [page] = await web.pages(last_hours(SITE, 24))
    whole, only = await web.page_timings(last_hours(SITE, 24))

    assert page["median_seconds"] == 10.0
    assert (await web.summary(last_hours(SITE, 24))).median_seconds == 10.0
    assert (whole["path"], whole["loads"], whole["cls"]) == (None, 1, 0.2)
    assert (only["path"], only["loads"], only["lcp_ms"]) == ("/", 1, 900.0)


async def test_page_timing_is_the_75th_percentile_of_the_loads(
    db: AsyncSession, site: App
) -> None:
    for load in (100, 200, 300, 400, 500):
        await _leave(db, "/", load_ms=str(load))
    # Not numbers, and a page opened without a load: neither is a load of the page.
    await _leave(db, "/", load_ms="abc", visible_ms="NaN")
    await _leave(db, "/", visible_ms="10")

    whole, page = await WebAnalyticsCoreService(db).page_timings(last_hours(SITE, 24))

    assert (whole["loads"], whole["load_ms"], whole["inp_ms"]) == (5, 400.0, None)
    assert (page["path"], page["load_ms"]) == ("/", 400.0)


async def test_a_flood_of_made_up_pages_is_cut(db: AsyncSession, site: App) -> None:
    for number in range(PAGES_SHOWN + 5):
        await _view(db, f"/{number}", visit=f"s{number}")
        await _leave(db, f"/{number}", load_ms="1")
    web = WebAnalyticsCoreService(db)
    assert len(await web.pages(last_hours(SITE, 24))) == PAGES_SHOWN
    assert len(await web.page_timings(last_hours(SITE, 24))) == PAGES_SHOWN + 1
    assert len((await web.visits_by(last_hours(SITE, 24)))["entry"]) == 10


# ── the pages ──


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


async def test_the_page_shows_what_the_beacon_posted(
    dashboard_client: AsyncClient, site: App
) -> None:
    def event(kind: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": uuid4().hex,
            "type": kind,
            "view_id": "c" * 32,
            "timestamp": datetime.now(UTC).isoformat(),
            "path": "/my_page",
            **fields,
        }

    posted = await dashboard_client.post(
        f"/api/v2/web/{PROJECT}/events",
        json={
            "visitor_id": "a" * 32,
            "visitor_kept": True,
            "session_id": "b" * 32,
            "events": [
                event("view", referrer_host="news.example", utm_source="mail"),
                event(
                    "leave",
                    visible_ms=12_300,
                    load_ms=1500,
                    ttfb_ms=900,
                    lcp_ms=5000,
                    inp_ms=50,
                    cls=0.05,
                ),
            ],
        },
        headers={"User-Agent": CHROME, "Origin": "https://www.example.com"},
    )
    assert posted.status_code == 204

    answer = await dashboard_client.get(f"/dashboard/web?app_id={SITE}")

    assert answer.status_code == 200
    text = _text(answer.text)
    for shown in ("/my_page", "news.example", "Chrome", "Windows", "100.0%", "12.3s"):
        assert shown in text, shown
    assert "1.5 s" in text
    assert "5.0 s" in text
    for rating in ("good", "needs improvement", "poor"):
        assert f'title="{rating}"' in answer.text
    assert "DB-IP" not in text, "no location was stored, so none is credited"
    assert "keep no visitor id" not in text


async def test_the_page_credits_the_location_data_and_names_uncounted_browsers(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/", country="DE", city="Berlin")
    await _view(db, "/", visitor="x", visit="x", visitor_not_kept="true")
    page = (await dashboard_client.get(f"/dashboard/web/content?app_id={SITE}")).text
    assert "IP Geolocation by DB-IP" in page
    assert 'href="https://db-ip.com"' in page
    assert "1 page views came from browsers that keep no visitor id" in _text(page)
    assert "No browser has reported a page load yet" in page


async def test_a_page_of_only_uncounted_browsers_renders(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/", visitor_not_kept="true")
    for path in ("web", "journey"):
        page = await dashboard_client.get(f"/dashboard/{path}/content?app_id={SITE}")
        assert page.status_code == 200
        assert "—" in page.text


@pytest.mark.parametrize(
    ("query", "shown"),
    [
        ("?app_id=", "All websites"),
        ("?app_id=test_app", "Select a website"),
        ("?app_id=never-seen", "Select a website"),
        (f"?app_id={SITE}", "No page views in the selected time range"),
    ],
)
async def test_the_page_asks_for_a_website_or_says_it_has_no_visits(
    dashboard_client: AsyncClient, site: App, sample_app: App, query: str, shown: str
) -> None:
    page = await dashboard_client.get(f"/dashboard/web/content{query}")
    assert page.status_code == 200
    assert shown in page.text


async def test_a_path_is_text_on_every_page(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    markup = "/<script>alert(1)</script>'\"_x"
    await _view(db, markup, utm_source="<b>mail</b>")
    await _view(db, "/next", after=5)
    await _leave(db, markup, load_ms="10", visible_ms="10")
    for path in ("web", "journey", "overview/top-screens", "features"):
        page = await dashboard_client.get(f"/dashboard/{path}?app_id={SITE}")
        assert page.status_code == 200
        assert "<script>alert" not in page.text, path
        assert "<b>mail" not in page.text, path
        assert "_x" in page.text, f"{path} shows the path as written"


# ── Journey for a website ──


async def test_a_websites_journey_ends_where_its_visits_end(
    db: AsyncSession, site: App
) -> None:
    await _view(db, "/", visit="a1", view_id="v1")
    await _leave(db, "/", visit="a1", after=9, view_id="v1", visible_ms="3000")
    await _view(db, "/my_page", visit="a1", after=10)
    await _view(db, "/", visitor="x", visit="x", visitor_not_kept="true")

    journey = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )

    assert journey["entry_points"] == [("/", 1)]
    assert journey["exit_screens"] == [("/my_page", 1)]
    [dwell] = journey["dwell_times"]
    assert (dwell["screen"], dwell["median_seconds"]) == ("/", 3.0)
    assert journey["transitions"] == [("/", "/my_page", 1)]
    assert journey["session_metrics"] is None
    assert journey["sankey_data"]["nodes"][0]["name"] == "Visit Start"
    assert journey["visit_metrics"].visits == 1


async def test_a_websites_flow_ends_in_the_pages_its_visits_left_from(
    db: AsyncSession, site: App
) -> None:
    """A page named like either end of the chart is a page of its own beside it."""
    await _view(db, "/", visit="a1", visitor="a")
    await _view(db, "Left the site", visit="a1", visitor="a", after=5)
    await _view(db, "Visit Start", visit="a1", visitor="a", after=10)
    await _view(db, "/", visit="b1", visitor="b")
    await _view(db, "/", visit="c1", visitor="c")

    journey = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )

    nodes, links = (journey["sankey_data"][part] for part in ("nodes", "links"))
    ends = [n for n in nodes if n.get("id") == "Left the site\x00"]
    assert [n["name"] for n in ends] == ["Left the site"]
    assert [n["name"] for n in nodes].count("Left the site") == 2
    assert [n["name"] for n in nodes].count("Visit Start") == 2
    left = [
        (link["source"], link["value"])
        for link in links
        if link["target"] == ends[0]["id"]
    ]
    assert left == [("/", 2), ("Visit Start", 1)]
    assert all(link["source"] != ends[0]["id"] for link in links)
    # ECharts names both ends of a link by their ids when the pointer is on it.
    assert links[0]["source"] == "Visit Start\x00"
    ids = [n.get("id", n["name"]) for n in nodes]
    assert len(ids) == len(set(ids))
    assert {link[end] for link in links for end in ("source", "target")} <= set(ids)


async def test_a_page_the_flow_shows_only_as_an_exit_is_a_node(
    db: AsyncSession, site: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commonest moves are drawn, so a page can be left whose moves are not among them."""
    monkeypatch.setattr("app.crud.web_crud.TRANSITIONS_SHOWN", 0)
    await _view(db, "/", visit="a1")
    await _view(db, "/last", visit="a1", after=5)

    journey = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )

    assert {"name": "/last"} in journey["sankey_data"]["nodes"]


async def test_the_flow_ends_in_the_last_column(db: AsyncSession, site: App) -> None:
    """The visit goes back to "/" and leaves from there, before the pages furthest along."""
    for step, page in enumerate(("/", "/a", "/b", "/")):
        await _view(db, page, visit="a1", after=step * 5)

    journey = await AnalyticsCoreService(db).get_user_journey_analytics(
        SITE, 24, last_hours(SITE, 24)
    )

    # Visit Start, "/", "/a", "/b", and then the end.
    assert journey["sankey_data"]["nodes"][-1] == {
        "id": "Left the site\x00",
        "name": "Left the site",
        "depth": 4,
    }


async def test_an_apps_flow_has_no_end_node(db: AsyncSession, sample_app: App) -> None:
    await _view(db, "home", app_id="test_app")
    journey = await AnalyticsCoreService(db).get_user_journey_analytics("test_app", 24)

    assert [n["name"] for n in journey["sankey_data"]["nodes"]] == ["App Start", "home"]
    assert len(journey["sankey_data"]["links"]) == 1


@pytest.mark.parametrize(
    ("app_id", "words", "others"),
    [
        (SITE, "Where Visitors Leave", "Where Users Leave"),
        ("test_app", "Where Users Leave", "Where Visitors Leave"),
    ],
)
async def test_the_journey_page_speaks_of_pages_or_screens(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    sample_app: App,
    app_id: str,
    words: str,
    others: str,
) -> None:
    await _view(db, "/my_page", app_id=app_id)
    page = (await dashboard_client.get(f"/dashboard/journey?app_id={app_id}")).text
    assert words in page
    assert others not in page
    assert ("· 1 views" in page) is (app_id == SITE)
    assert "/my_page" in page
    assert "/My Page" not in page


# ── the nav ──


def _nav(page: str) -> list[str]:
    links = page.split('<nav aria-label="Main"', 1)[1].split("</nav>")[0]
    return re.findall(r">\s*([A-Z][a-z]+)\s*</a>", links)


@pytest.mark.parametrize("path", ["/dashboard/events", "/apps/", "/data/"])
async def test_the_nav_shows_the_pages_of_the_selected_apps_kind(
    dashboard_client: AsyncClient, site: App, sample_app: App, path: str
) -> None:
    shown = {}
    for app_id in (SITE, "test_app", ""):
        dashboard_client.cookies.set("analytics_app_id", app_id)
        shown[app_id] = _nav((await dashboard_client.get(path)).text)
    assert shown[SITE] == ["Web", "Journey", "Events", "Explorer"]
    assert "Web" not in shown["test_app"]
    assert "Devices" in shown["test_app"]
    assert {"Web", "Devices"} <= set(shown[""])


async def test_a_deleted_website_still_shows_its_visits(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/kept")
    site.deleted_at = datetime.now(UTC)
    await db.flush()
    page = await dashboard_client.get(f"/dashboard/web/content?app_id={SITE}")
    assert "/kept" in page.text


# ── screens with nobody at them ──


async def _shown(
    db: AsyncSession, path: str, screen: str, minutes: float, **event: Any
) -> None:
    ms = minutes * 60_000
    await _store(
        db, "screen_shown", path, visitor=screen, visit=None, shown_ms=str(ms), **event
    )


async def test_screens_are_counted_apart_from_people(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/", visitor="ann", visit="a1")
    people = await WebAnalyticsCoreService(db).summary(last_hours(SITE, 24 * 7))
    days_ago = START - timedelta(days=3)
    await _shown(db, "/wall", "kiosk-1", 90, at=days_ago)
    await _shown(db, "/wall", "kiosk-1", 30)
    await _shown(db, "/wall", "kiosk-2", 60)
    await _shown(db, "/rain", "kiosk-2", 12)
    await _shown(db, "/wall", "kiosk-9", 600, at=START - timedelta(days=30))
    service = WebAnalyticsCoreService(db)

    assert await service.summary(last_hours(SITE, 24 * 7)) == people
    assert [page["path"] for page in await service.pages(last_hours(SITE, 0))] == ["/"]
    shown = await service.screens_shown(last_hours(SITE, 24 * 7))
    assert shown is not None
    assert (shown.screens, shown.hours) == (2, 3.2)
    assert shown.pages == [("/wall", 2, 3.0), ("/rain", 1, 0.2)]
    assert shown.days[0][1] == 1
    assert sum(count for _, count in shown.days) == 3
    assert len(shown.days) >= 4, "the days with none are there too"

    page = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}&hours=168")).text
    assert "2 screens showed pages for" in page
    assert "web-screens-chart" in page
    saw = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}&saw=%2F")).text
    assert "web-screens-chart" not in saw


async def test_a_website_of_screens_alone_shows_them(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    assert await WebAnalyticsCoreService(db).screens_shown(last_hours(SITE, 24)) is None
    await _shown(db, "/wall", "kiosk-1", 30)
    page = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}")).text
    assert "No Visits" in page
    assert "1 screen showed pages for" in page
