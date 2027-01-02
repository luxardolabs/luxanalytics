# luxarch:browser-smoke-journeys asset v2 - emitted once by `luxarch --emit browser-smoke-journeys`; this file is yours, and re-emitting never replaces it.
"""This repo's browser-smoke settings, sign-in and journeys (tests/browser/journeys.py). YOURS.

`make smoke-browser` runs it with the guard's conftest.py and test_pages.py beside it. Write each
journey as a person uses the page: find things by role and label (`page.get_by_role("button",
name="Save")`, `page.get_by_label("Email")`), let Playwright's auto-waiting and `expect(...)` wait,
and never sleep. Logic belongs in the pytest suite; a journey proves the browser half (an HTMX swap
lands, a form posts, a script runs). --playbook browser-smoke.
"""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import Any, Literal

    from playwright.sync_api import Browser, Page, Route

# --- EDIT THIS: the signed-in roles every page is judged as, one dev-stack test user each. A role
# `member` signs in with the credentials sign_in takes (below), from the environment (or the
# git-ignored SMOKE_BROWSER_ENV_FILE): SMOKE_BROWSER_MEMBER_USER and SMOKE_BROWSER_MEMBER_PASSWORD, or
# SMOKE_BROWSER_MEMBER_PASSWORD alone for a sign-in with no user name (a PIN). A role missing any of
# them fails the run. Empty: every page is judged signed out only, and a page that needs a sign-in
# fails.
ROLES: tuple[str, ...] = ("operator",)

# --- EDIT THIS: pages the smoke must not visit, each with the reason (shown in every run). A page
# whose visit changes state is one: a GET logout ends the signed-in session the other pages use.
SKIP_PAGES: dict[str, str] = {
    "/": "sends everyone on, to the sign-in page or the overview: both are judged",
    "/api/v1/events/stats": "a JSON route that needs signed headers",
    "/api/v2/events/stats": "a JSON route that needs signed headers",
    "/apps/export/json": "a file download, which the pytest suite reads",
    "/data/totals": "a file download, which the pytest suite reads",
    "/health": "internal: the proxy answers 404",
    "/health/ready": "internal: the proxy answers 404",
    "/metrics": "internal: the proxy answers 404",
}

# --- EDIT THIS: pages that send a signed-in person elsewhere on purpose (a landing page that forwards
# to the app), each with the reason: judged signed out as any page; signed in, their move is expected.
FORWARDS_SIGNED_IN: dict[str, str] = {
    "/login": "sends someone already signed in to the overview",
}

# --- EDIT THIS: pages that answer an HTML fragment (what htmx swaps into a page), not a whole page,
# each with the reason (shown in every run). axe still judges a fragment's content, without the rules
# only a whole page can meet (a lang, a title, landmarks); a fragment path that answers a whole page
# fails the run.
FRAGMENTS: dict[str, str] = {
    "/apps/list": "the apps table",
    "/apps/new": "the new-app slide-over panel",
    "/data/report": "the retention report",
    "/dashboard/apps-dropdown": "the nav's app picker",
    "/dashboard/overview/event-types": "an overview card",
    "/dashboard/overview/timeline": "an overview card",
    "/dashboard/overview/top-screens": "an overview card",
    "/dashboard/overview/content": "the page's content",
    "/dashboard/events/content": "the page's content",
    "/dashboard/devices/content": "the page's content",
    "/dashboard/errors/content": "the page's content",
    "/dashboard/performance/content": "the page's content",
    "/dashboard/features/content": "the page's content",
    "/dashboard/journey/content": "the page's content",
    "/dashboard/web/content": "the page's content",
    "/dashboard/web/visits/content": "the page's content",
    "/dashboard/feedback/content": "the page's content",
    "/dashboard/explorer/content": "the page's content",
}

# --- EDIT THIS: axe impacts that fail a page. `serious` and `critical` always do; add "moderate"
# (and "minor") to raise the bar.
AXE_FAIL_IMPACTS: set[str] = {"serious", "critical"}


# --- EDIT THIS: how a person signs in, through the app's real sign-in form. Called once per role per
# run on a page whose base URL is the stack; the browser state it leaves is saved and reused by every
# test of that role. Its parameters say what it takes: (page, user, password), or (page, password)
# for a sign-in with no user name (a PIN); nothing else. End it by waiting for something only a
# signed-in person sees, so a failed sign-in fails here and is never saved.
def sign_in(page: Page, user: str, password: str) -> None:
    page.goto("/login")
    page.get_by_label("Username").fill(user)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("button", name="Logout")).to_be_visible()


# The app the dev stack is seeded with (app/scripts/seed_sdk_app.py).
SEEDED_APP = "sdk-integration"


def test_a_time_pill_is_selected_and_reloads_the_page_for_its_window(
    user_page: Page,
) -> None:
    user_page.goto("/dashboard/events")
    week = user_page.get_by_role("button", name="7D", exact=True)
    month = user_page.get_by_role("button", name="30D", exact=True)
    for pill, other, hours in ((month, week, "720"), (week, month, "168")):
        with user_page.expect_response(
            lambda r, h=hours: "/events/content" in r.url and f"hours={h}" in r.url
        ) as reload:
            pill.click()
        assert reload.value.status == 200
        expect(pill).to_have_attribute("aria-pressed", "true")
        expect(other).to_have_attribute("aria-pressed", "false")
        expect(user_page).to_have_url(re.compile(rf"[?&]hours={hours}\b"))


@pytest.mark.parametrize(
    "path", ["/dashboard/overview", "/dashboard/events", "/apps/", "/data/"]
)
def test_no_page_is_wider_than_a_phone(user_page: Page, path: str) -> None:
    user_page.set_viewport_size({"width": 375, "height": 800})
    user_page.goto(path)
    user_page.wait_for_load_state("networkidle")
    assert user_page.evaluate("document.documentElement.scrollWidth") <= 375
    expect(user_page.get_by_role("link", name="Health")).to_be_visible()


def test_a_websites_filter_is_a_link_and_its_dates_a_form(user_page: Page) -> None:
    """On whatever websites the stack holds: the filter's tag, the dates and Back need no visits."""
    user_page.goto("/dashboard/web?app_id=")
    websites = user_page.locator("#page-content table a")
    if not websites.count():
        expect(user_page.get_by_text("Website Selection Required")).to_be_visible()
        return
    websites.first.click()
    expect(user_page).to_have_url(re.compile(r"[?&]app_id=[^&]"))
    unfiltered = user_page.url

    user_page.goto(f"{unfiltered}&referrer=nobody.example")
    tag = user_page.get_by_role("link", name=re.compile("From: nobody.example"))
    expect(tag).to_be_visible()
    expect(user_page.get_by_text("match these filters")).to_be_visible()

    user_page.get_by_label("From", exact=True).fill("2026-01-01")
    user_page.get_by_label("to", exact=True).fill("2026-01-02")
    user_page.get_by_role("button", name="Show days").click()
    expect(user_page).to_have_url(re.compile("from=2026-01-01&to=2026-01-02"))
    expect(tag).to_be_visible()

    tag.click()
    expect(tag).to_have_count(0)
    expect(user_page).to_have_url(re.compile("from=2026-01-01&to=2026-01-02"))
    user_page.go_back()
    expect(tag).to_be_visible()


def test_the_copy_button_copies_the_dsn_then_resets(user_page: Page) -> None:
    user_page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    user_page.goto("/apps/")
    row = user_page.get_by_role("row").filter(has_text=SEEDED_APP)
    row.get_by_role("button").first.click()
    copy = user_page.get_by_role("button", name="Copy", exact=True)
    copy.click()
    expect(user_page.get_by_role("button", name="Copied!")).to_be_visible()
    expect(copy).to_be_visible()
    copied = user_page.evaluate("navigator.clipboard.readText()")
    assert copied.startswith("https://")
    expect(user_page.get_by_text(copied, exact=True)).to_be_visible()


def test_saving_an_app_closes_its_panel(user_page: Page) -> None:
    """Saved as it is: nothing about the app changes."""
    user_page.goto("/apps/")
    row = user_page.get_by_role("row").filter(has_text=SEEDED_APP)
    row.get_by_role("button", name="Edit").click()
    panel = user_page.get_by_role("dialog")
    panel.get_by_role("button", name="Save").click()
    expect(user_page.get_by_text("updated", exact=False).first).to_be_visible()
    expect(panel).to_have_count(0)


def test_a_refusal_is_a_notice_the_next_request_takes_away(
    unwatched_operator: Page,
) -> None:
    page = unwatched_operator
    page.goto("/apps/")
    row = page.get_by_role("row").filter(has_text=SEEDED_APP)
    expect(row).to_be_visible()
    region = page.locator("#htmx-error-region")
    page.evaluate("htmx.ajax('GET', '/apps/no_such_app/edit', '#panel-container')")
    expect(region).to_contain_text("no longer here")
    row.get_by_role("button", name="Edit").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    expect(region).to_be_empty()


def test_an_address_with_no_page_says_so(unwatched_operator: Page) -> None:
    page = unwatched_operator
    page.goto("/no-such-page")
    page.get_by_role("link", name="Back to dashboard").click()
    expect(page.get_by_role("navigation", name="Main")).to_be_visible()


def test_a_button_brightens_under_the_pointer(user_page: Page) -> None:
    user_page.goto("/apps/")
    button = user_page.get_by_role("button", name="New App")
    expect(button).to_have_css("filter", "none")
    button.hover()
    expect(button).to_have_css("filter", "brightness(1.1)")


@pytest.mark.parametrize("width", [1024, 1280, 1440, 1920])
def test_every_page_link_is_in_sight_on_a_computer(user_page: Page, width: int) -> None:
    user_page.set_viewport_size({"width": width, "height": 900})
    user_page.goto("/dashboard/overview?app_id=")
    bar = user_page.get_by_role("navigation", name="Main")
    for label in ("Overview", "Explorer"):
        link = bar.get_by_role("link", name=label)
        box, outer = link.bounding_box(), bar.locator("..").bounding_box()
        assert box is not None and outer is not None
        assert box["x"] >= outer["x"] - 1
        assert box["x"] + box["width"] <= outer["x"] + outer["width"] + 1


def test_the_data_page_tries_a_retention_and_looks_up_an_id(user_page: Page) -> None:
    user_page.goto("/data/")
    report = user_page.locator("#retention-report")
    expect(report).to_contain_text("past their retention")
    days = user_page.get_by_label("Try another setting (days)")
    days.fill("36500")
    user_page.get_by_role("button", name="Show").click()
    expect(report).to_contain_text('Trying "Deleted after 36500 days"')

    user_page.get_by_label("Device, visitor or user id").fill("nobody-has-this-id")
    user_page.get_by_role("button", name="Find").click()
    expect(user_page.get_by_text("Nothing is stored under this id")).to_be_visible()
    expect(user_page.get_by_role("button", name="Erase for good")).to_have_count(0)


# A site that serves the deployed beacon from its own domain, as docs/web-analytics.md sets one up,
# with the content policy the fleet's sites have. Every request to it is answered here.
SITE = "https://beacon.test"
BEACON_TAG = '<script defer src="/_lx/b.js"></script>'
SITE_PAGE = """<!doctype html><html lang="en"><head><title>private title</title>
<script defer src="/_lx/b.js"></script></head><body><h1>Page</h1>
<button onclick="history.pushState({}, '', '/second')">Next</button></body></html>"""


def _beacon_site(
    page: Page, tags: int = 1, html: str = SITE_PAGE, status: int = 200
) -> list[dict[str, Any]]:
    """Serve SITE to the page's browser, the tag `tags` times over; returns the batches it posts."""
    script = page.request.get("/static/js/beacon.js").text()
    html = html.replace(BEACON_TAG, BEACON_TAG * tags)
    batches: list[dict[str, Any]] = []

    def answer(route: Route) -> None:
        path = route.request.url.removeprefix(SITE)
        if path == "/_lx/e":
            batches.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(status=204)
        elif path == "/_lx/b.js":
            route.fulfill(body=script, content_type="text/javascript")
        else:
            route.fulfill(
                status=status,
                body=html,
                content_type="text/html",
                headers={
                    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; connect-src 'self'"
                },
            )

    page.context.route(f"{SITE}/**", answer)
    # The beacon counts no automated browser; this one stands in for a person's.
    page.context.add_init_script(
        "Object.defineProperty(Navigator.prototype, 'webdriver', {get: () => false})"
    )
    return batches


def test_the_beacon_reports_views_and_time_and_nothing_private(anon_page: Page) -> None:
    page = anon_page
    batches = _beacon_site(page)

    def events() -> list[dict[str, Any]]:
        return [event for batch in batches for event in batch["events"]]

    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(
            f"{SITE}/first?token=s3cret&utm_source=mail#s3cret",
            referer="https://news.example/search?q=s3cret",
        )
    # The page left and the page opened are sent together, and may be answered in either order.
    with (
        page.expect_response(lambda r: '"leave"' in (r.request.post_data or "")),
        page.expect_response(lambda r: '"/second"' in (r.request.post_data or "")),
    ):
        page.get_by_role("button", name="Next").click()

    # A page left by loading another reports as it unloads, which interception does not see.
    seen = {(event["type"], event["path"]): event for event in events()}
    assert set(seen) == {("view", "/first"), ("leave", "/first"), ("view", "/second")}
    landing, left = seen["view", "/first"], seen["leave", "/first"]
    assert landing["referrer_host"] == "news.example"
    assert landing["utm_source"] == "mail"
    assert left["view_id"] == landing["view_id"]
    assert left["visible_ms"] > 0
    assert left["load_ms"] > 0
    assert len({(b["visitor_id"], b["session_id"]) for b in batches}) == 1
    sent = json.dumps(batches)
    assert "s3cret" not in sent
    assert "private title" not in sent

    page.evaluate("window.lxForget()")
    assert page.evaluate("Object.keys(localStorage)") == ["lx_withdrawn"]


def test_the_beacon_says_whether_the_browser_kept_its_id(anon_page: Page) -> None:
    page = anon_page
    batches = _beacon_site(page)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    page.context.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get: () => { throw new Error('refused'); }})"
    )
    sent = len(batches)
    with page.expect_response(lambda r: '"/other"' in (r.request.post_data or "")):
        page.goto(f"{SITE}/other")
    assert batches[0]["visitor_kept"] is True
    other = [b for b in batches[sent:] if b["events"][0]["path"] == "/other"]
    assert other[0]["visitor_kept"] is False


def test_a_tag_met_twice_counts_once(anon_page: Page) -> None:
    page = anon_page
    batches = _beacon_site(page, tags=2)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    with page.expect_response(
        lambda r: (
            '"/second"' in (r.request.post_data or "")
            and '"view"' in (r.request.post_data or "")
        )
    ):
        page.get_by_role("button", name="Next").click()
    views = [e["path"] for b in batches for e in b["events"] if e["type"] == "view"]
    assert views == ["/first", "/second"]


def test_consent_withdrawn_in_one_tab_ends_the_counting_in_the_others(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _beacon_site(page)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    other = page.context.new_page()
    with other.expect_response(f"{SITE}/_lx/e"):
        other.goto(f"{SITE}/other")
    other.evaluate("window.lxForget()")
    sent = len(batches)

    page.get_by_role("button", name="Next").click()
    expect(page).to_have_url(f"{SITE}/second")
    # A tag added after a new consent counts again, under a new id: by its first post, whatever
    # the withdrawn tab was going to send has been sent.
    other.goto(f"{SITE}/printed-before-the-withdrawal")
    assert other.evaluate("Object.keys(localStorage)") == ["lx_withdrawn"]
    other.evaluate("localStorage.removeItem('lx_withdrawn')")
    with other.expect_response(f"{SITE}/_lx/e"):
        other.goto(f"{SITE}/agreed")
    after = batches[sent:]
    assert [(e["type"], e["path"]) for b in after for e in b["events"]] == [
        ("view", "/agreed")
    ]
    assert after[0]["visitor_id"] != batches[0]["visitor_id"]


CONSENT_PAGE = """<!doctype html><html lang="en"><head><title>A site</title>
<meta name="lx-beacon" content="/_lx/b.js">
<script defer src="/consent.js"></script></head><body><h1>Page</h1></body></html>"""


def _consent_site(page: Page, html: str = CONSENT_PAGE) -> list[dict[str, Any]]:
    """SITE with the consent script a website copies, as the stack serves it."""
    script = page.request.get("/static/js/beacon-consent.js")
    assert script.ok
    batches = _beacon_site(page, html=html)
    page.context.route(
        f"{SITE}/consent.js",
        lambda route: route.fulfill(body=script.text(), content_type="text/javascript"),
    )
    return batches


def _answer(page: Page, choice: str) -> list[str]:
    """The visitor's choice, and what the browser then keeps."""
    kept: list[str] = page.evaluate(
        "choice => { document.dispatchEvent(new Event(choice)); return Object.keys(localStorage).sort(); }",
        choice,
    )
    return kept


def test_a_first_decline_stores_nothing_and_a_withdrawal_leaves_only_its_mark(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _consent_site(page)
    page.goto(f"{SITE}/first")
    assert _answer(page, "analytics-declined") == []
    assert batches == []

    with page.expect_response(f"{SITE}/_lx/e"):
        _answer(page, "analytics-accepted")
    assert [(e["type"], e["path"]) for b in batches for e in b["events"]] == [
        ("view", "/first")
    ]
    assert _answer(page, "analytics-withdrawn") == ["lx_withdrawn"]

    # Agreed again on the same page: the mark goes, and the visitor is a new one.
    with page.expect_response(f"{SITE}/_lx/e"):
        _answer(page, "analytics-accepted")
    assert batches[-1]["visitor_id"] != batches[0]["visitor_id"]
    # The server has no record that this visitor agreed, and the script runs: a decline ends it.
    assert _answer(page, "analytics-declined") == ["lx_withdrawn"]


@pytest.mark.parametrize("left", ["lx_visitor", "lx_session"])
def test_ids_that_outlived_their_consent_go_on_a_page_without_the_script(
    anon_page: Page, left: str
) -> None:
    page = anon_page
    _consent_site(page)
    page.goto(f"{SITE}/first")
    page.evaluate("key => localStorage.setItem(key, 'left behind')", left)
    assert _answer(page, "analytics-declined") == ["lx_withdrawn"]


def test_a_decline_ends_the_script_in_a_browser_that_refuses_storage(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _consent_site(page, CONSENT_PAGE + '<a href="#" id="next">Next</a>')
    page.context.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get: () => { throw new Error('refused'); }})"
    )
    page.goto(f"{SITE}/first")
    choose = "choice => { document.dispatchEvent(new Event(choice)); }"
    with page.expect_response(f"{SITE}/_lx/e"):
        page.evaluate(choose, "analytics-accepted")
    page.evaluate(choose, "analytics-declined")
    sent = len(batches)
    page.evaluate("history.pushState({}, '', '/second')")
    page.wait_for_timeout(500)
    assert batches[sent:] == []


def test_agreeing_on_a_page_that_may_not_be_counted_does_not_count_it(
    anon_page: Page,
) -> None:
    page = anon_page
    mark = '<meta name="lx-beacon" content="/_lx/b.js">'
    batches = _consent_site(page, CONSENT_PAGE.replace(mark, ""))
    page.goto(f"{SITE}/confirm/s3cret")
    page.evaluate("localStorage.setItem('lx_withdrawn', '1')")
    assert _answer(page, "analytics-accepted") == []
    expect(page.locator("script[src='/_lx/b.js']")).to_have_count(0)
    assert batches == []


@pytest.fixture
def unwatched_page(browser: Browser) -> Iterator[Page]:
    """For a page that fails on purpose: the runner fails its own pages for any error on them."""
    context = browser.new_context(base_url=os.environ["SMOKE_URL"].strip())
    yield context.new_page()
    context.close()


@pytest.fixture
def unwatched_operator(
    browser: Browser, auth_state: Callable[[str], str]
) -> Iterator[Page]:
    """The same, signed in."""
    context = browser.new_context(
        base_url=os.environ["SMOKE_URL"].strip(), storage_state=auth_state("operator")
    )
    yield context.new_page()
    context.close()


ACTIONS_PAGE = """<!doctype html><html lang="en"><head><title>private title</title>
<script defer src="/_lx/b.js"></script></head><body>
<a href="https://apps.example/app/s3cret?id=s3cret" data-lx-action="App Store">s3cret text</a>
<a href="/files/guide.pdf?token=s3cret">Guide</a>
<a href="/plain">Plain</a>
<button id="stuck">Stuck</button>
<form data-lx-action="Newsletter"><input name="email" aria-label="Email"><button>Join</button></form>
<script>document.body.style.height = "4000px";
document.addEventListener('click', e => { if (e.target.closest('a')) e.preventDefault() });
document.addEventListener('submit', e => e.preventDefault());</script></body></html>"""


def _events(batches: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for b in batches for e in b["events"] if e["type"] == kind]


def _done(page: Page, path: str = "/done") -> None:
    """Move on from the page: its `leave` takes along what waits to be sent."""
    # What a page reports a moment later, such as an error nobody handled, is queued by then.
    page.evaluate("new Promise(later => setTimeout(later, 50))")
    with page.expect_response(lambda r: '"leave"' in (r.request.post_data or "")):
        page.evaluate("path => history.pushState({}, '', path)", path)


def _open(page: Page, body: str) -> list[dict[str, Any]]:
    """Open a page of SITE with this body, whose links and forms lead nowhere."""
    batches = _beacon_site(
        page,
        html=f"""<!doctype html><html lang="en"><head><title>private title</title>
{BEACON_TAG}<script>
for (const name of ['click', 'auxclick'])
  document.addEventListener(name, e => {{ if (e.composedPath().some(n => n.localName === 'a')) e.preventDefault() }});
document.addEventListener('submit', e => e.preventDefault());
</script></head><body>{body}</body></html>""",
    )
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    return batches


def test_the_beacon_reports_what_a_visitor_did_and_nothing_they_wrote(
    unwatched_page: Page,
) -> None:
    page = unwatched_page
    batches = _beacon_site(page, html=ACTIONS_PAGE, status=404)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    page.get_by_role("link", name="s3cret text").click()
    page.get_by_role("link", name="Guide").click()
    page.get_by_role("link", name="Plain").click()
    page.get_by_label("Email").fill("s3cret@example.com")
    page.get_by_role("button", name="Join").click()
    page.get_by_role("button", name="Stuck").click(click_count=5)
    page.evaluate("window.lxAction('Signed up')")
    page.evaluate(
        """new Promise(seen => {
            addEventListener('scroll', () => seen(), {once: true});
            scrollTo(0, document.body.scrollHeight);
        })"""
    )
    _done(page)

    view = _events(batches, "view")[0]
    assert [(e["label"], e["view_id"]) for e in _events(batches, "action")] == [
        ("App Store", view["view_id"]),
        ("Signed up", view["view_id"]),
    ]
    assert [(e["link_host"], e["label"]) for e in _events(batches, "link")] == [
        ("apps.example", "App Store")
    ]
    assert [e["file"] for e in _events(batches, "download")] == ["/files/guide.pdf"]
    assert [e["label"] for e in _events(batches, "form")] == ["Newsletter"]
    assert [e["element"] for e in _events(batches, "rage_click")] == ["button"]
    assert _events(batches, "leave")[0]["scroll_pct"] == 100
    # The status is the browser's to report, and not every browser does.
    assert view.get("status") in (404, None)
    assert {b["beacon_version"] for b in batches} == {1}
    assert "s3cret" not in json.dumps(batches)


def test_many_clicks_leave_in_few_posts(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, '<button data-lx-action="Next">Next</button>')
    page.get_by_role("button").click(click_count=30)
    _done(page)
    assert len(_events(batches, "action")) == 30
    assert len(batches) <= 7
    assert max(len(b["events"]) for b in batches) <= 20


@pytest.mark.parametrize(
    ("thrown", "error_type"),
    [
        ("new TypeError('Jane Doe')", "TypeError"),
        ("new File(['x'], 'Jane Doe.pdf')", "Error"),
        ("{id: 7, name: 'Jane', email: 'jane@example.com'}", "Error"),
        ("Object.assign(new Error('x'), {name: 'Jane Doe'})", "Error"),
        ("'Jane Doe'", "Error"),
    ],
)
def test_an_error_is_reported_by_type_whatever_was_thrown(
    unwatched_page: Page, thrown: str, error_type: str
) -> None:
    page = unwatched_page
    batches = _open(page, "")
    page.evaluate(f"() => {{ Promise.reject({thrown}) }}")
    _done(page)
    assert [e["error_type"] for e in _events(batches, "error")] == [error_type]
    assert "Jane" not in json.dumps(batches)


def test_a_script_error_says_where_and_is_reported_once(unwatched_page: Page) -> None:
    page = unwatched_page
    batches = _open(page, "")
    page.evaluate(
        """() => {
            const at = (file, line, message, error) => dispatchEvent(new ErrorEvent('error',
                {error, message, filename: location.origin + file, lineno: line}));
            for (let i = 0; i < 9; i++) at('/first', 0, 'ResizeObserver loop completed', null);
            for (let i = 0; i < 9; i++) at('/app.js?v=s3cret', 7, 's3cret', new TypeError('s3cret'));
            at('/b.js', 1, '', new RangeError('s3cret'));
        }"""
    )
    _done(page)
    assert [
        (e["error_type"], e["file"], e["line"]) for e in _events(batches, "error")
    ] == [("TypeError", "/app.js", 7), ("RangeError", "/b.js", 1)]
    assert "s3cret" not in json.dumps(batches)


def test_an_error_the_site_dealt_with_is_no_trouble(unwatched_page: Page) -> None:
    page = unwatched_page
    batches = _open(
        page,
        "<script>addEventListener('unhandledrejection', e => e.preventDefault())</script>",
    )
    page.evaluate("() => { Promise.reject(new TypeError('x')) }")
    _done(page)
    assert _events(batches, "error") == []


# As if the last thing done on the site was 31 minutes ago.
IDLE = """() => { const [id] = localStorage.lx_session.split('.');
localStorage.lx_session = id + '.' + (Date.now() - 31 * 60000) }"""


def test_an_error_in_an_idle_tab_makes_no_visit(unwatched_page: Page) -> None:
    page = unwatched_page
    batches = _open(page, "")
    page.evaluate(IDLE)
    with page.expect_response(lambda r: '"error"' in (r.request.post_data or "")):
        page.evaluate("() => { Promise.reject(new TypeError('x')) }")
    assert len(_events(batches, "view")) == 1
    assert len({b["session_id"] for b in batches}) == 1


def test_something_done_after_an_idle_half_hour_begins_a_visit_and_keeps_the_last(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _open(page, '<button data-lx-action="Play">Play</button>')
    page.evaluate(IDLE)
    page.get_by_role("button").click()
    _done(page)
    before, after = dict.fromkeys(b["session_id"] for b in batches)
    seen = [(b["session_id"], e["type"]) for b in batches for e in b["events"]]
    assert sorted(seen[:4]) == sorted(
        [(before, "view"), (before, "leave"), (after, "view"), (after, "action")]
    )


TALL = """<div id="tall"></div><script>
const grow = () => { document.getElementById('tall').style.height = '8000px' };</script>"""


@pytest.mark.parametrize("grows", ["grow()", "setTimeout(grow, 20)"])
def test_a_page_never_scrolled_was_seen_to_its_first_screen(
    anon_page: Page, grows: str
) -> None:
    page = anon_page
    batches = _open(page, f"{TALL}<script>{grows}</script>")
    _done(page)
    assert _events(batches, "leave")[0]["scroll_pct"] < 20


SCROLL_TO = """y => new Promise(seen => {
    addEventListener('scroll', () => seen(), {once: true}); scrollTo(0, y) })"""


def test_the_next_page_does_not_begin_at_the_last_ones_depth(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, f"{TALL}<script>grow()</script>")
    page.evaluate(SCROLL_TO, 99999)
    _done(page, "/second")
    page.evaluate(SCROLL_TO, 0)
    _done(page)
    depth = {e["path"]: e["scroll_pct"] for e in _events(batches, "leave")}
    assert depth["/first"] == 100
    assert depth["/second"] < 20


def test_a_menu_that_stops_the_scrolling_does_not_change_the_depth(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _open(page, f"{TALL}<script>grow()</script>")
    page.evaluate("document.body.style.position = 'fixed'")
    _done(page)
    assert _events(batches, "leave")[0]["scroll_pct"] < 20


def test_the_last_pages_scrolling_is_not_the_next_ones(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, f"{TALL}<script>grow()</script>")
    page.evaluate(SCROLL_TO, 5000)
    _done(page, "/second")
    # Still moving when the address changed; then the new page is drawn, from its top.
    page.evaluate(SCROLL_TO, 7000)
    page.evaluate(SCROLL_TO, 0)
    _done(page, "/third")
    page.mouse.wheel(0, 3000)
    page.evaluate("new Promise(later => setTimeout(later, 300))")
    page.evaluate(SCROLL_TO, 0)
    _done(page)
    depth = {e["path"]: e["scroll_pct"] for e in _events(batches, "leave")}
    assert depth["/second"] < 20
    assert depth["/third"] > 40


def test_a_form_in_a_shadow_root_is_counted_once(anon_page: Page) -> None:
    page = anon_page
    batches = _open(
        page,
        _shadow(
            '<form data-lx-action="News"><input aria-label="Email"><button>Join</button></form>'
        )
        + "<script>document.querySelector('my-card').shadowRoot.addEventListener('submit', e => e.preventDefault())</script>",
    )
    page.get_by_role("button", name="Join").click()
    page.get_by_label("Email").press("Enter")
    _done(page)
    assert [e["label"] for e in _events(batches, "form")] == ["News", "News"]


def _shadow(html: str) -> str:
    return f"""<my-card></my-card><script>document.querySelector('my-card')
        .attachShadow({{mode: 'open'}}).innerHTML = `{html}`</script>"""


OUT = '<a href="https://out.example/"><b id="x">out</b></a>'


@pytest.mark.parametrize(
    "html",
    [
        OUT,
        _shadow(OUT),
        '<svg width="50" height="50"><a href="https://out.example/"><rect id="x" width="50" height="50"/></a></svg>',
        f'<form data-lx-action="Newsletter">{OUT}</form>',
    ],
    ids=["html", "shadow", "svg", "in a named form"],
)
def test_a_link_out_is_counted_however_it_is_written(
    anon_page: Page, html: str
) -> None:
    page = anon_page
    batches = _open(page, html)
    page.locator("#x").click()
    _done(page)
    assert [(e["link_host"], e.get("label")) for e in _events(batches, "link")] == [
        ("out.example", None)
    ]


NAMED_CONTROL = '<input id="box" type="checkbox" data-lx-action="Dark"><label for="box" id="x">Dark</label>'
SWITCH = '<label data-lx-action="Dark"><input type="checkbox"><span id="x">Dark</span></label>'


@pytest.mark.parametrize(
    ("html", "button", "times"),
    [
        ('<button id="x" data-lx-action="Dark">Dark</button>', "left", 1),
        ('<button id="x" data-lx-action="Dark">Dark</button>', "middle", 0),
        (SWITCH, "left", 1),
        (SWITCH.replace('type="checkbox"', 'type="checkbox" disabled'), "left", 1),
        (NAMED_CONTROL, "left", 1),
        (f'<div data-lx-action="Dark">{OUT}</div>', "middle", 1),
    ],
    ids=[
        "button",
        "middle on a button",
        "label",
        "disabled",
        "named control",
        "middle on a link",
    ],
)
def test_one_click_is_one_action(
    anon_page: Page, html: str, button: Literal["left", "middle"], times: int
) -> None:
    page = anon_page
    batches = _open(page, html)
    # Forced: Playwright waits for a disabled control's label to be enabled.
    page.locator("#x").click(button=button, force=True)
    _done(page)
    assert len(_events(batches, "action")) == times


@pytest.mark.parametrize("html", ['<button id="x">Dark</button>', SWITCH])
@pytest.mark.parametrize(("clicks", "times"), [(3, 0), (5, 1)])
def test_a_rage_click_is_a_fourth_fast_click(
    anon_page: Page, html: str, clicks: int, times: int
) -> None:
    page = anon_page
    batches = _open(page, html)
    page.locator("#x").click(click_count=clicks)
    _done(page)
    assert len(_events(batches, "rage_click")) == times


AGREE = '<input id="box" type="checkbox" data-lx-action="Agreed">'
TERMS = f'<label>{AGREE} <span id="x">I accept the</span> <a href="https://out.example/">terms</a> <button type="button">More</button></label>'


@pytest.mark.parametrize(
    "around",
    [
        "{}",
        "<form data-lx-action='News'>{}</form>",
        "<section data-lx-action='Panel'>{}</section>",
    ],
)
@pytest.mark.parametrize("clicked", ["#x", "#box"])
def test_a_labels_click_is_its_controls(
    anon_page: Page, around: str, clicked: str
) -> None:
    page = anon_page
    batches = _open(page, around.format(TERMS))
    page.locator(clicked).click()
    _done(page)
    assert page.locator("#box").is_checked()
    assert [e["label"] for e in _events(batches, "action")] == ["Agreed"]


@pytest.mark.parametrize("role", ["link", "button"])
def test_a_link_or_button_in_a_label_is_not_its_control(
    anon_page: Page, role: Literal["link", "button"]
) -> None:
    page = anon_page
    batches = _open(page, TERMS)
    page.get_by_role(role).click(click_count=5)
    _done(page)
    assert not page.locator("#box").is_checked()
    assert _events(batches, "action") == []
    assert all("label" not in e for e in _events(batches, "link"))
    assert [e["element"] for e in _events(batches, "rage_click")] == [
        "a" if role == "link" else "button"
    ]


@pytest.mark.parametrize("nested", [0, 1, 2])
def test_a_form_placed_in_a_component_is_counted_once(
    anon_page: Page, nested: int
) -> None:
    page = anon_page
    form = '<form data-lx-action="News"><button>Join</button></form>'
    for _ in range(nested):
        form = f"<my-card>{form}</my-card>"
    batches = _open(
        page,
        form
        + """<script>document.querySelectorAll('my-card').forEach(card => {
            card.attachShadow({mode: 'open'}).innerHTML = '<slot></slot>' })</script>""",
    )
    page.get_by_role("button").click()
    _done(page)
    assert [e["label"] for e in _events(batches, "form")] == ["News"]


def test_a_component_that_passes_its_forms_event_on_sends_one_form(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _open(
        page,
        _shadow('<form data-lx-action="News"><button>Join</button></form>')
        + """<script>{ const card = document.querySelector('my-card');
        card.shadowRoot.addEventListener('submit', e => { e.preventDefault();
            card.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true})) }) }</script>""",
    )
    page.get_by_role("button").click()
    _done(page)
    assert [e["label"] for e in _events(batches, "form")] == ["News"]


@pytest.mark.parametrize("touched", [True, False])
def test_a_short_page_left_by_back_is_not_measured_as_the_last_one(
    anon_page: Page, touched: bool
) -> None:
    page = anon_page
    batches = _open(
        page,
        f"""<h1>Page</h1>{TALL}<script>grow();
        addEventListener('popstate', grow);</script>""",
    )
    page.evaluate("history.pushState({}, '', '/short')")
    page.evaluate("document.getElementById('tall').style.height = '10px'")
    if touched:
        page.get_by_role("heading").click()
    with page.expect_response(
        lambda r: (
            '"/short"' in (r.request.post_data or "")
            and '"leave"' in (r.request.post_data or "")
        )
    ):
        page.evaluate("history.back()")
    [left] = [e for e in _events(batches, "leave") if e["path"] == "/short"]
    assert left.get("scroll_pct") == (100 if touched else None)


def test_a_place_on_a_page_named_like_a_file_is_no_download(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, '<a href="#top">Top</a><a href="/files/b.pdf">B</a>')
    page.evaluate("history.pushState({}, '', '/files/report.pdf')")
    page.get_by_role("link", name="Top").click()
    page.get_by_role("link", name="B").click()
    _done(page)
    assert [e["file"] for e in _events(batches, "download")] == ["/files/b.pdf"]


def test_what_moves_on_the_page_is_measured(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, "<div id='late'></div><p>Text that is pushed down</p>")
    shifts = page.evaluate(
        """() => PerformanceObserver.supportedEntryTypes.includes('layout-shift')
        && new Promise(shifted => {
            new PerformanceObserver(() => setTimeout(() => shifted(true), 50)).observe({type: 'layout-shift', buffered: true});
            document.getElementById('late').style.height = '300px';
        })"""
    )
    _done(page)
    # Only some browsers report layout shifts.
    assert (_events(batches, "leave")[0].get("cls", 0) > 0) is shifts


def test_one_burst_of_clicks_is_one_rage_click(anon_page: Page) -> None:
    page = anon_page
    batches = _open(page, '<button id="x">Dark</button>')
    # The delay is waited on the press and again after it: 280 ms from click to click.
    page.locator("#x").click(click_count=9, delay=140)
    _done(page)
    assert len(_events(batches, "rage_click")) == 1


def test_no_rage_in_scripted_clicks_a_held_key_or_different_buttons(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _open(page, _shadow("".join(f"<button>{n}</button>" for n in range(4))))
    page.get_by_role("button", name="0").evaluate(
        "button => { for (let i = 0; i < 9; i++) button.click() }"
    )
    for n in range(4):
        page.get_by_role("button", name=str(n)).click()
    page.get_by_role("button", name="0").focus()
    for _ in range(9):
        page.keyboard.down("Enter")
    page.keyboard.up("Enter")
    _done(page)
    assert _events(batches, "rage_click") == []


def test_closing_a_dialog_is_no_form_sent(anon_page: Page) -> None:
    page = anon_page
    batches = _open(
        page,
        "<dialog open><form method='dialog'><button>Close</button></form></dialog>",
    )
    page.get_by_role("button").click()
    _done(page)
    assert _events(batches, "form") == []


def test_leaving_a_browser_out_never_fails_the_site(anon_page: Page) -> None:
    page = anon_page
    page.context.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get: () => { throw new Error('refused'); }})"
    )
    batches = _open(page, '<button data-lx-action="Play">Play</button>')
    sent = len(batches)
    page.evaluate("window.lxIgnore()")
    page.get_by_role("button").click()
    page.evaluate("window.lxIgnore(false)")
    page.evaluate("dispatchEvent(new Event('pagehide'))")
    # What the page had posted would be answered before this.
    page.evaluate("fetch('/after')")
    assert batches[sent:] == []


def test_an_ignored_browser_is_not_counted_until_it_is_let_back_in(
    anon_page: Page,
) -> None:
    page = anon_page
    batches = _beacon_site(page)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/first")
    # As the guide has it, which works on a page without the tag too.
    page.evaluate("localStorage.setItem('lx_ignore', '1')")
    page.goto(f"{SITE}/ignored")
    sent = len(batches)
    page.evaluate("window.lxAction('Signed up')")
    page.evaluate("window.lxForget()")
    page.goto(f"{SITE}/still-ignored")
    page.evaluate("localStorage.removeItem('lx_withdrawn')")
    page.evaluate("window.lxIgnore(false)")
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/counted")
    assert [e["path"] for b in batches[sent:] for e in b["events"]] == ["/counted"]


SCREEN_PAGE = SITE_PAGE.replace(
    "<script defer", "<script defer data-lx-screen"
).replace("</button>", '</button><a href="/wall">Wall</a>')


def _minutes(batches: list[dict[str, Any]]) -> dict[str, float]:
    shown: dict[str, float] = {}
    for event in _events(batches, "shown"):
        assert event["shown_ms"] <= 3_600_000, "the server takes no longer one"
        path = event["path"]
        shown[path] = shown.get(path, 0) + event["shown_ms"] / 60_000
    return shown


def test_a_screen_sends_only_what_it_showed_and_for_how_long(anon_page: Page) -> None:
    """From page to page, and to one the address moves to without a load, an hour together."""
    page = anon_page
    page.clock.install()
    batches = _beacon_site(page, html=SCREEN_PAGE)
    for path in ("/rain", "/wall") * 3:
        page.goto(f"{SITE}{path}")
        page.clock.run_for(300_000)
        page.get_by_role("button", name="Next").click()
        page.clock.run_for(60_000)
    assert batches == []
    with page.expect_response(f"{SITE}/_lx/e"):
        page.clock.run_for(1_500_000)
    [batch] = batches
    assert set(batch) == {
        "visitor_id",
        "visitor_kept",
        "session_id",
        "beacon_version",
        "events",
    }
    minutes = _minutes(batches)
    assert set(minutes) == {"/rain", "/wall", "/second"}
    assert minutes["/rain"] == pytest.approx(15, abs=1)
    assert minutes["/wall"] == pytest.approx(15, abs=1)
    assert minutes["/second"] == pytest.approx(30, abs=2)
    assert "lx_session" not in page.evaluate("Object.keys(localStorage)")
    page.evaluate("window.lxForget()")
    assert page.evaluate("Object.keys(localStorage)") == ["lx_withdrawn"]
    page.clock.run_for(7_200_000)
    assert len(batches) == 1


def test_accepting_on_a_screen_starts_it_as_one(anon_page: Page) -> None:
    page = anon_page
    page.clock.install()
    mark = '<meta name="lx-beacon"'
    batches = _consent_site(page, CONSENT_PAGE.replace(mark, f"{mark} data-lx-screen"))
    page.goto(f"{SITE}/wall")
    _answer(page, "analytics-accepted")
    page.wait_for_function("window.lxCounting")
    with page.expect_response(f"{SITE}/_lx/e"):
        page.clock.run_for(3_660_000)
    assert {e["type"] for b in batches for e in b["events"]} == {"shown"}


@pytest.mark.parametrize("slides", [60, 300])
def test_every_page_of_a_long_playlist_arrives(anon_page: Page, slides: int) -> None:
    page = anon_page
    page.clock.install()
    batches = _beacon_site(page, html=SCREEN_PAGE)
    name = "a-page-with-a-name-as-long-as-a-shop-or-a-catalog-gives-to-what-it-sells"
    page.goto(f"{SITE}/first")
    for n in range(slides):
        page.evaluate("path => history.pushState({}, '', path)", f"/{name}-{n}")
        page.clock.run_for(3_600_000 // slides)
    page.clock.run_for(180_000)
    page.wait_for_timeout(500)
    assert len(_minutes(batches)) >= slides


def test_windows_of_one_browser_send_times_the_server_takes(anon_page: Page) -> None:
    page = anon_page
    page.clock.install()
    batches = _beacon_site(page, html=SCREEN_PAGE)
    page.goto(f"{SITE}/wall")
    page.evaluate(
        "localStorage.lx_screen = JSON.stringify({since: 0, pages: {'/wall': 5460000}})"
    )
    with page.expect_response(f"{SITE}/_lx/e"):
        page.clock.run_for(61_000)
    assert _minutes(batches)["/wall"] == pytest.approx(92, abs=1)


@pytest.mark.parametrize(
    "kept",
    [
        "x",
        "null",
        "7",
        '{"since":0,"pages":"x"}',
        '{"since":0,"pages":[]}',
        '{"since":9e15,"pages":{}}',
    ],
)
def test_a_screen_goes_on_after_a_record_that_is_not_its_own(
    anon_page: Page, kept: str
) -> None:
    page = anon_page
    page.clock.install()
    batches = _beacon_site(page, html=SCREEN_PAGE)
    page.goto(f"{SITE}/wall")
    page.evaluate("kept => { localStorage.lx_screen = kept }", kept)
    page.clock.run_for(3_780_000)
    page.wait_for_timeout(200)
    assert _minutes(batches)["/wall"] > 55


def test_a_screen_reached_without_a_load_ends_the_persons_counting(
    anon_page: Page,
) -> None:
    """Staff sign in, and a swap brings the wall's page with its tag."""
    page = anon_page
    page.clock.install()
    batches = _beacon_site(page)
    with page.expect_response(f"{SITE}/_lx/e"):
        page.goto(f"{SITE}/login")
    page.evaluate(
        """() => { const tag = document.createElement('script');
        tag.src = '/_lx/b.js'; tag.setAttribute('data-lx-screen', '');
        document.head.append(tag); }"""
    )
    page.wait_for_function("window.lxCounting === 'screen'")
    page.evaluate("history.pushState({}, '', '/wall')")
    with page.expect_response(lambda r: '"shown"' in (r.request.post_data or "")):
        page.clock.run_for(3_720_000)
    assert [e["path"] for e in _events(batches, "view")] == ["/login"]
    assert _events(batches, "leave") == []
