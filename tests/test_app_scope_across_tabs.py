"""The app cookie is every tab's: a page says which app it shows, All Apps included, and the nav
selector names the app of the page it is on. The events page keeps its filters in the address."""

import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_model import App
from app.models.event_model import Event

pytestmark = pytest.mark.db

ORIGIN = "https://localhost"


async def _seed(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    for app_id in ("test_app", "other_app"):
        await db.execute(
            insert(Event).values(
                id=uuid4(),
                app_id=app_id,
                name=f"probe_{app_id}",
                timestamp=now,
                received_at=now,
                platform="ios",
            )
        )


async def _select(client: AsyncClient, app_id: str) -> None:
    answer = await client.post("/set-app-context", data={"app_id": app_id})
    client.cookies.set(
        "analytics_app_id", answer.headers["set-cookie"].split("=", 1)[1].split(";")[0]
    )


async def _selected(client: AsyncClient, page: str = "") -> str:
    menu = await client.get(
        "/dashboard/apps-dropdown", headers={"HX-Current-URL": f"{ORIGIN}{page}"}
    )
    chosen = re.findall(r'<option value="([^"]*)"\s+selected', menu.text)
    assert len(chosen) == 1
    return str(chosen[0])


async def test_an_all_apps_page_keeps_all_apps_when_another_tab_switches(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    await _seed(db)
    page = (await dashboard_client.get("/dashboard/events")).text
    pill = re.findall(r'hx-get="(/dashboard/events/content\?[^"]*)"', page)[0]
    await _select(dashboard_client, "other_app")

    kept = (await dashboard_client.get(pill.replace("&amp;", "&"))).text
    bare = (await dashboard_client.get("/dashboard/events/content")).text

    assert "Probe Test App" in kept and "Probe Other App" in kept
    assert "Probe Test App" not in bare


async def test_the_selector_names_the_app_of_its_page(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    await _seed(db)
    await _select(dashboard_client, "other_app")

    assert await _selected(dashboard_client, "/dashboard/events") == "other_app"
    assert (
        await _selected(dashboard_client, "/dashboard/overview?app_id=test_app")
        == "test_app"
    )
    assert await _selected(dashboard_client, "/dashboard/events?app_id=") == ""


async def test_a_deleted_app_that_is_still_selected_is_listed(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    """With no option selected a browser shows the first, "All Apps", over a filtered page."""
    await _seed(db)
    await _select(dashboard_client, "test_app")
    await dashboard_client.delete("/apps/test_app")

    assert await _selected(dashboard_client) == "test_app"


# ── The events page's filters ────────────────────────────────────────────────────────────────────


async def test_the_events_form_sends_what_is_typed_with_the_current_window(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    await _seed(db)
    page = (await dashboard_client.get("/dashboard/events?search_q=probe&hours=6")).text

    form = page.partition('<form id="events-filter"')[2].partition(">")[0]
    assert 'hx-trigger="input delay:400ms"' in form
    assert re.search(r'name="search_q" type="text" value="probe"', page)
    # Bound to the pills' own state: the window a pill just chose, before its answer is back.
    assert (
        '<input type="hidden" name="hours" value="6" :value="selected" '
        'form="events-filter">' in page
    )


async def test_a_filtered_list_puts_its_filters_in_the_address(
    dashboard_client: AsyncClient, sample_app: App
) -> None:
    query = "hours=168&app_id=&event_name=a%26b&search_q=x"
    url = f"/dashboard/events/content?{query}"
    from_page = await dashboard_client.get(url, headers={"HX-Target": "page-content"})
    from_overview = await dashboard_client.get(url)

    address = urlsplit(from_page.headers["HX-Replace-Url"])
    assert address.path == "/dashboard/events"
    assert parse_qs(address.query, keep_blank_values=True) == {
        "hours": ["168"],
        "app_id": [""],
        "event_name": ["a&b"],
        "search_q": ["x"],
    }
    assert "HX-Replace-Url" not in from_overview.headers


@pytest.mark.parametrize(
    "area",
    [
        "overview",
        "events",
        "devices",
        "errors",
        "performance",
        "features",
        "journey",
        "feedback",
        "explorer",
    ],
)
async def test_a_time_pill_keeps_its_page_address_in_step(
    dashboard_client: AsyncClient, area: str
) -> None:
    page = (await dashboard_client.get(f"/dashboard/{area}?app_id=a%26b")).text
    addresses = re.findall(r'hx-replace-url="([^"]*)"', page)

    assert len(addresses) == 8
    assert addresses[0] == f"/dashboard/{area}?hours=1&amp;app_id=a%26b"


async def test_htmx_keeps_no_page_in_the_browsers_storage(
    dashboard_client: AsyncClient,
) -> None:
    page = (await dashboard_client.get("/dashboard/overview")).text

    assert """<meta name="htmx-config" content='{"historyCacheSize": 0}'>""" in page


async def test_an_all_apps_page_link_stays_on_all_apps(
    dashboard_client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    for _ in range(30):
        await _seed(db)
    page = (await dashboard_client.get("/dashboard/events")).text
    link = re.findall(r'href="(/dashboard/events\?[^"]*page=2[^"]*)"', page)[0]
    await _select(dashboard_client, "other_app")

    second = (await dashboard_client.get(link.replace("&amp;", "&"))).text

    assert second.count("Probe Test App") + second.count("Probe Other App") == 10
    assert "Probe Test App" in second
    assert await _selected(dashboard_client, link.replace("&amp;", "&")) == ""
    switched = await dashboard_client.post(
        "/set-app-context",
        data={"app_id": "test_app"},
        headers={"HX-Current-URL": f"{ORIGIN}{link.replace('&amp;', '&')}"},
    )
    assert "all_apps" not in switched.headers["HX-Redirect"]
