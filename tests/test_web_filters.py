"""A website's pages narrowed to some visits: filters, exact days, the period before, single visits and
every website together."""

import html
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.query_params import WEB_FILTERS, WebQuery
from app.crud.visit_crud import visit_crud
from app.crud.web_crud import FILTERS, STEPS_SHOWN
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.schemas.web_analytics_schema import NO_REFERRER, WebSelection
from app.services.core.web_analytics_core_service import WebAnalyticsCoreService
from tests.website_rows import counts, last_hours

pytestmark = pytest.mark.db

SITE = "www"
NOW = datetime.now(UTC)
START = NOW - timedelta(hours=2)


def _website(app_id: str, name: str) -> App:
    return App(
        id=uuid4(),
        public_id=f"public_{app_id}".ljust(32, "0"),
        project_id=str(7000000000000000 + len(app_id)),
        app_id=app_id,
        name=name,
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = _website(SITE, "Main site")
    db.add(app)
    await db.flush()
    return app


async def _event(
    db: AsyncSession,
    name: str,
    path: str,
    visit: str,
    *,
    visitor: str | None = None,
    at: datetime = START,
    after: int = 0,
    app_id: str = SITE,
    device_type: str = "Desktop",
    **properties: str,
) -> None:
    event_id = uuid4()
    moment = at + timedelta(seconds=after)
    await db.execute(
        insert(Event).values(
            id=event_id,
            app_id=app_id,
            name=name,
            timestamp=moment,
            received_at=moment,
            session_id=visit,
            device_id=visitor or f"visitor-of-{visit}",
            device_type=device_type,
            platform="web",
            properties={"screen": path, "view_id": uuid4().hex, **properties},
        )
    )
    await visit_crud.merge(db, app_id, [event_id])


async def _view(db: AsyncSession, path: str, visit: str, **event: Any) -> None:
    await _event(db, "screen_viewed", path, visit, **event)


@pytest_asyncio.fixture
async def visits(db: AsyncSession, site: App) -> None:
    """Three visits, and a browser that keeps no id."""
    google = {"referrer_host": "google.com", "country": "DE", "browser": "Firefox"}
    await _view(db, "/", "g1", city="Berlin", region="Berlin", os="Linux", **google)
    await _view(db, "/pricing", "g1", after=10, status="200", view_id="p1")
    await _event(
        db, "link_clicked", "/pricing", "g1", after=20, link_host="apps.example"
    )
    await _event(
        db, "page_left", "/pricing", "g1", after=30, visible_ms="4000", view_id="p1"
    )
    await _view(db, "/old", "g2", status="404", device_type="Mobile", **google)
    await _view(
        db, "/", "m1", utm_source="mail", utm_campaign="june", country="US", after=60
    )
    await _view(db, "/", "none", visitor_not_kept="true", referrer_host="google.com")


def test_every_filter_of_the_address_is_one_the_queries_know() -> None:
    assert set(WEB_FILTERS) == set(FILTERS)


@pytest.mark.parametrize(
    ("filters", "found"),
    [
        ({"referrer": "google.com"}, 2),
        ({"referrer": NO_REFERRER}, 1),
        ({"campaign": "mail / june"}, 1),
        ({"entry": "/"}, 2),
        ({"exit": "/pricing"}, 1),
        ({"saw": "/"}, 2),
        ({"saw": "/pricing"}, 1),
        ({"action": "Link: apps.example"}, 1),
        ({"missing": "/old"}, 1),
        ({"missing": "/pricing"}, 0),
        ({"country": "DE"}, 2),
        ({"city": "Berlin, Berlin, DE"}, 1),
        ({"browser": "Firefox"}, 2),
        ({"os": "Linux"}, 1),
        ({"device_type": "Mobile"}, 1),
        ({"referrer": "google.com", "saw": "/pricing"}, 1),
        ({"referrer": "google.com", "country": "US"}, 0),
        ({"referrer": "' OR 1=1 --"}, 0),
    ],
)
async def test_a_filter_picks_visits_in_every_figure(
    db: AsyncSession, visits: None, filters: dict[str, str], found: int
) -> None:
    web = WebAnalyticsCoreService(db)
    chosen = last_hours(SITE, 24, **filters)

    summary = await web.summary(chosen)
    listed, total = await web.visits(chosen, skip=0, limit=10)

    assert (summary.visits, summary.visitors, summary.unkept_views) == (found, found, 0)
    assert (len(listed), total) == (found, found)
    assert summary.views == sum(visit.page_views for visit in listed)
    assert sum(p.views for p in await web.timeline(chosen)) == summary.views
    assert sum(p["views"] for p in await web.pages(chosen)) == summary.views


async def test_a_page_filter_shows_all_those_visits_saw(
    db: AsyncSession, visits: None
) -> None:
    web = WebAnalyticsCoreService(db)
    chosen = last_hours(SITE, 24, saw="/pricing")
    assert {p["path"] for p in await web.pages(chosen)} == {"/", "/pricing"}
    assert (await web.journey(chosen)).transitions == [("/", "/pricing", 1)]


async def test_a_filtered_visit_is_whole_past_the_end_of_the_range(
    db: AsyncSession, site: App
) -> None:
    await _view(db, "/", "late", at=START)
    await _view(db, "/pricing", "late", at=START, after=7200 - 60)
    web = WebAnalyticsCoreService(db)
    first_hour = WebSelection(
        SITE, START - timedelta(minutes=1), START + timedelta(minutes=59)
    )
    filtered = WebSelection(SITE, first_hour.start, first_hour.end, {"saw": "/pricing"})
    assert (await web.summary(first_hour)).views == 1
    assert (await web.summary(filtered)).views == 2
    assert sum(p.views for p in await web.timeline(filtered)) == 2


async def test_each_row_says_how_its_visits_went(
    db: AsyncSession, visits: None
) -> None:
    # Twice in one visit is one visit that did it.
    await _event(db, "link_clicked", "/", "g1", after=40, link_host="apps.example")
    await _event(db, "action_performed", "/", "m1", after=70, label="Signed up")
    await _event(db, "form_submitted", "/", "m1", after=80)

    found = await WebAnalyticsCoreService(db).visits_by(last_hours(SITE, 24))

    google = next(row for row in found["referrer"] if row.value == "google.com")
    assert (google.visits, google.bounces, google.acted) == (2, 1, 1)
    assert (google.bounce_rate, google.action_rate) == (50.0, 50.0)
    assert counts(found["action"]) == [
        ("Action: Signed up", 1),
        ("Form", 1),
        ("Link: apps.example", 1),
    ]
    assert counts(found["missing"]) == [("/old", 1)]


# ── the period before ──


async def test_the_period_before_is_as_long_and_ends_where_the_range_begins(
    db: AsyncSession, site: App
) -> None:
    web = WebAnalyticsCoreService(db)
    await _view(db, "/", "v1", visitor="ann", at=NOW - timedelta(hours=47))
    await _view(db, "/", "v2", visitor="ann", at=NOW - timedelta(hours=3))
    assert await web.summary_before(last_hours(SITE, 24)) is None, "partly uncounted"

    await _view(db, "/", "v0", visitor="bob", at=NOW - timedelta(hours=50))
    before = await web.summary_before(last_hours(SITE, 24))

    assert before is not None
    assert (before.visits, before.visitors) == (1, 1)
    # She came back since, and had not by then.
    assert before.returning == 0
    assert (await web.summary(last_hours(SITE, 24))).returning == 1
    assert await web.summary_before(last_hours(SITE, 0)) is None


async def test_the_page_says_what_changed(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/", "old", at=NOW - timedelta(hours=60))
    await _view(db, "/", "was", at=NOW - timedelta(hours=30))
    for visit in ("a", "b", "c"):
        await _view(db, "/", visit)
    await _view(db, "/next", "a", after=5)

    page = _text((await dashboard_client.get(f"/dashboard/web?app_id={SITE}")).text)
    ever = _text(
        (await dashboard_client.get(f"/dashboard/web?app_id={SITE}&hours=0")).text
    )

    assert "Visits 3 +200% , was 1" in page
    assert "Bounce rate 66.7% -33.3 pts , was 100.0%" in page
    assert "was " not in ever
    assert "No comparison" not in ever


# ── days ──


@pytest.mark.parametrize(
    ("query", "start", "end"),
    [
        ({"from": "2026-03-02", "to": "2026-03-03"}, (2026, 3, 2), (2026, 3, 4)),
        ({"from": "2026-03-03", "to": "2026-03-02"}, (2026, 3, 2), (2026, 3, 4)),
        ({"from": "2026-03-02", "hours": "6"}, (2026, 3, 2), (2026, 5, 1)),
        ({"to": "2026-03-02", "from": ""}, None, (2026, 3, 3)),
        ({"from": "2026-05-01", "to": "2026-05-09"}, (2026, 5, 1), (2026, 5, 1)),
        ({"from": "2027-01-01"}, (2027, 1, 1), (2027, 1, 1)),
    ],
)
def test_days_are_whole_and_never_ahead_of_now(
    query: dict[str, str],
    start: tuple[int, int, int] | None,
    end: tuple[int, int, int],
) -> None:
    window = WebQuery.model_validate(query).window(datetime(2026, 5, 1, tzinfo=UTC))
    assert window == (
        datetime(*start, tzinfo=UTC) if start else None,
        datetime(*end, tzinfo=UTC),
    )


@pytest.mark.parametrize("day", ["0001-01-01", "9999-12-31", "monday"])
def test_a_day_no_calendar_field_offers_is_refused(day: str) -> None:
    with pytest.raises(ValidationError):
        WebQuery.model_validate({"from": day})


# ── the pages ──


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _links(page: str) -> list[str]:
    return [html.unescape(link) for link in re.findall(r'href="([^"]+)"', page)]


async def test_a_row_adds_its_filter_and_takes_it_away_again(
    dashboard_client: AsyncClient, visits: None
) -> None:
    here = f"/dashboard/web?app_id={SITE}&hours=24"
    page = (await dashboard_client.get(here)).text
    google = f"{here}&referrer=google.com"
    assert google in _links(page)

    filtered = (await dashboard_client.get(google)).text

    assert "From: google.com" in _text(filtered)
    assert here in _links(filtered), "the row and the tag both undo it"
    assert f"{google}&saw=%2Fpricing" in _links(filtered)
    assert f"/dashboard/journey?app_id={SITE}&hours=24&referrer=google.com" in _links(
        filtered
    )
    assert '<input type="hidden" name="referrer" value="google.com">' in filtered
    assert "/content?app_id=www&hours=" not in _links(filtered)


async def test_empty_dates_leave_the_range_as_it_was(
    dashboard_client: AsyncClient, visits: None
) -> None:
    page = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}&hours=168")).text
    assert '<input type="hidden" name="hours" value="168">' in page
    query = f"app_id={SITE}&hours=168&from=&to="
    same = (await dashboard_client.get(f"/dashboard/web?{query}")).text
    assert f"/dashboard/web/visits?app_id={SITE}&hours=168" in _links(same)


async def test_every_page_of_a_website_takes_the_filters_and_days(
    dashboard_client: AsyncClient, visits: None
) -> None:
    today = f"{START:%Y-%m-%d}"
    query = f"app_id={SITE}&from={today}&to={today}&missing=/old"
    for path in ("web", "web/content", "web/visits", "web/visits/content", "journey"):
        page = await dashboard_client.get(f"/dashboard/{path}?{query}")
        assert page.status_code == 200, path
        text = _text(page.text)
        assert "Page not found: /old" in text, path
        assert "/pricing" not in text, path
    empty = await dashboard_client.get(f"/dashboard/web?app_id={SITE}&saw=/nowhere")
    assert "match these filters" in empty.text


async def test_a_filter_is_text_in_the_page_and_in_its_links(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    odd = "/<script>alert(1)</script>'\"&saw=x#y"
    await _view(db, odd, "v1", utm_source="javascript:alert(1)")
    for path in ("web", "web/visits", "journey"):
        page = await dashboard_client.get(
            f"/dashboard/{path}", params={"app_id": SITE, "saw": odd}
        )
        assert page.status_code == 200
        assert "<script>alert" not in page.text, path
        assert "&lt;script&gt;" in page.text, path
        assert not [link for link in _links(page.text) if link.startswith("java")]


async def test_a_row_whose_address_is_too_long_for_a_web_server_is_text(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    first, last = "/" + "\U00020000" * 400, "/" + "\U00020001" * 400
    await _view(db, first, "v1")
    await _view(db, last, "v1", after=5)
    page = await dashboard_client.get(
        "/dashboard/web", params={"app_id": SITE, "entry": first}
    )
    assert page.status_code == 200
    assert last in page.text
    assert max(map(len, _links(page.text))) <= 7500
    assert not [link for link in _links(page.text) if "saw=" in link]


async def test_switching_the_app_leaves_the_filters_behind(
    dashboard_client: AsyncClient, site: App
) -> None:
    answer = await dashboard_client.post(
        "/set-app-context",
        data={"app_id": "other"},
        headers={
            "HX-Request": "true",
            "HX-Current-URL": "https://x.test/dashboard/web"
            "?app_id=www&from=2026-01-01&referrer=google.com&saw=%2F&page=3",
        },
    )
    assert answer.headers["HX-Redirect"] == "/dashboard/web?from=2026-01-01"


@pytest.mark.parametrize(
    "query", ["from=0001-01-01", "to=x", "hours=-1", "saw=%00", f"saw={'a' * 1001}"]
)
async def test_an_address_no_page_makes_is_refused(
    dashboard_client: AsyncClient, site: App, query: str
) -> None:
    for path in ("web", "journey", "web/visits"):
        page = await dashboard_client.get(f"/dashboard/{path}?app_id={SITE}&{query}")
        assert page.status_code == 422, path


async def test_a_point_of_the_chart_leads_to_its_days(
    dashboard_client: AsyncClient, db: AsyncSession, visits: None
) -> None:
    await _view(db, "/", "before", at=NOW - timedelta(days=20))
    month = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}&hours=720")).text
    day = f"{START:%Y-%m-%d}"
    assert f"app_id={SITE}\\u0026from={day}\\u0026to={day}" in month or (
        f"from={day}&amp;to={day}" in month or f"from={day}&to={day}" in month
    )
    one_day = (await dashboard_client.get(f"/dashboard/web?app_id={SITE}")).text
    assert "data-point-urls" not in one_day


# ── single visits ──


async def test_a_visit_shows_its_steps_in_order(
    dashboard_client: AsyncClient, visits: None
) -> None:
    text = _text(
        (await dashboard_client.get(f"/dashboard/web/visit/g1?app_id={SITE}")).text
    )
    steps = text.split("Step by step")[1]
    assert re.search(r"/ [\d:]{8} /pricing 4\.0s [\d:]{8} Link: apps\.example", steps)
    missing = await dashboard_client.get(f"/dashboard/web/visit/g2?app_id={SITE}")
    assert "not found" in missing.text


@pytest.mark.parametrize("app_id", ["", "other", SITE])
async def test_a_visit_of_another_app_or_of_none_is_not_shown(
    dashboard_client: AsyncClient, visits: None, app_id: str
) -> None:
    visit = "never" if app_id == SITE else "g1"
    page = await dashboard_client.get(f"/dashboard/web/visit/{visit}?app_id={app_id}")
    assert page.status_code == 200
    assert "No such visit" in page.text
    assert "/pricing" not in page.text


async def test_a_visit_names_its_referrer_beside_its_campaign(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    await _view(db, "/", "v1", referrer_host="reddit.com", utm_source="mail")
    page = await dashboard_client.get(f"/dashboard/web/visit/v1?app_id={SITE}")
    assert "From reddit.com, mail" in _text(page.text)
    assert "Actions 0" in _text(page.text)


async def test_a_visit_without_end_is_cut_and_says_so(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for number in range(STEPS_SHOWN + 3):
        await _view(db, f"/{number}", "long", after=number)
    page = _text(
        (await dashboard_client.get(f"/dashboard/web/visit/long?app_id={SITE}")).text
    )
    assert f"Only the first {STEPS_SHOWN} steps are shown" in page
    assert f"ended on /{STEPS_SHOWN + 2}" in page


async def test_the_list_of_visits_is_paged_with_its_filters(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    for number in range(55):
        await _view(db, "/", f"v{number}", after=number, country="DE")
    page = (
        await dashboard_client.get(f"/dashboard/web/visits?app_id={SITE}&country=DE")
    ).text
    assert "to 50 of 55" in _text(page)
    [following] = {link for link in _links(page) if "page=2" in link}
    assert "country=DE" in following
    second = (await dashboard_client.get(following)).text
    assert second.count('title="Show this visit"') == 5


# ── every website ──


async def test_all_apps_lists_every_website(
    dashboard_client: AsyncClient, db: AsyncSession, visits: None, sample_app: App
) -> None:
    db.add(_website("blog-site", "The blog"))
    await db.flush()
    page = (await dashboard_client.get("/dashboard/web?app_id=&hours=168")).text
    text = _text(page)
    assert re.search(r"Main site 3 3 — 66\.7% 33\.3% The blog 0 0", text)
    assert f"/dashboard/web?app_id={SITE}&hours=168" in _links(page)
    assert sample_app.name not in text.split("All websites")[1]


async def test_a_date_reads_back_as_the_field_wrote_it() -> None:
    assert WebQuery.model_validate({"from": "2026-03-02"}).days == (
        date(2026, 3, 2),
        None,
    )
