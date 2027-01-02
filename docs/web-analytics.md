# Web analytics

LuxAnalytics counts the visits to your own websites: pages, visitors, where they came from, their browser, how they move through the site, and how long pages take to load and are looked at.

A website is an app of type **Website** (Apps, New App). It names the hosts its pages are served from, and events from any other host are refused. Its panel shows the script tag, the DSN and the events endpoint used below.

The site serves the beacon from its own domain, so a `connect-src 'self'` content policy needs no change and no cross-origin request is made. Its own app can do that, or the proxy in front of it.

## Setting up a site from its own app

The site's app serves the script and passes the visits on, so nothing in front of it changes. What to build around it, and how to prove it works, is in [website-onboarding.md](website-onboarding.md). It needs one setting, the website's **DSN** from its panel. It is a secret: it stays on the server, never in a page or a log.

**1. The module.** Copy [scripts/website/luxanalytics.py](../scripts/website/luxanalytics.py) into a FastAPI app, unchanged. It answers `/_lx/b.js` with the script, passes a visitor's post to `/_lx/e` on, and says what a page's `<head>` gets. The app it runs in, not only its tests, needs Python 3.11, Starlette 0.35 or later (an earlier one shortens the path of a page in a mounted app), `httpx`, and `anyio` 4.16.0 or later (`httpx` installs it; an earlier one can leave a connection open when connecting takes as long as the limit). What belongs to the site goes in through three functions, plain ones and not `async`:

```python
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates

from luxanalytics import LuxAnalytics


def visitor_address(request: Request) -> str | None:
    """The address this app's own trusted-proxy code finds, never a header as it arrived."""
    return request.client.host if request.client else None


def may_count(request: Request) -> bool:
    """Not a page of the admin area, nor one whose path holds a secret or what was a query."""
    path = request.scope["path"].lower()
    if "admin" in path.split("/"):
        return False
    return not any(word in path for word in ("?", "#", "%", "confirm"))


def has_consent(request: Request) -> bool:
    """Only a recorded yes, to the policy that names LuxAnalytics."""
    return request.cookies.get("consent") == "analytics-v2"


luxanalytics = LuxAnalytics(
    os.environ.get("LUXANALYTICS_DSN", ""),
    visitor_address=visitor_address,
    may_count=may_count,
    has_consent=has_consent,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await luxanalytics.close()


app = FastAPI(lifespan=lifespan)
app.include_router(luxanalytics.router)

templates = Jinja2Templates(
    "templates",
    context_processors=[lambda request: {"luxanalytics_tag": luxanalytics.tag(request)}],
)
```

Include the router in the site's outermost app, without a prefix and before the site's own routes and mounts, also when its pages are in apps mounted in it: the tag names the script there, and an app mounted at `/` or a route such as `/{lang}/{page}` that comes first answers for it. One process serves one website.

Copy [luxanalytics_head.html](../scripts/website/luxanalytics_head.html) beside the templates, unchanged, and put `{% include "luxanalytics_head.html" %}` in the `<head>` of every layout.

- **`visitor_address` is the one to get right.** Behind a proxy, `request.client` is the proxy unless the app's trusted-proxy code has set it. Without a valid address a post is not sent, and the module logs a warning.
- **A DSN of the wrong shape stops the start.** The error does not repeat it. Settings that check it themselves must not either: Pydantic puts the value in its error unless `hide_input_in_errors` is set.
- **For a visitor with a yes, the answer is 413** for a post over 64 KB, 429 over 120 posts a minute from one visitor (an IPv4 address, the one an IPv6 address carries included, or an IPv6 /64), and 204 for anything else, whatever LuxAnalytics said. Each of the site's processes counts the limit for itself; LuxAnalytics has limits of its own behind it.
- **A post is passed on only with a yes that holds now.** `has_consent` is asked for every post too: a tab opened before the answer expired, or before the policy changed, sends its visits no further than the site.
- **Every limit on a body lets `/_lx/e` take 64 KB,** the proxy's and the app's own middleware included. One that stops at 16 KB loses the larger posts before the module sees them.
- **LuxAnalytics cannot slow or break a page.** A page waits three seconds at most for the script, and only while there is no copy to serve. A failure of any kind is a warning in the site's log, without the key or the visitor's address.
- **LuxAnalytics' answer stays on the server.** Its headers hold cookies and an HTTPS policy for its own host, and must not reach the site's visitors. The module keeps no cookie either: each post has a client of its own.
- **A site that traces its requests** instruments `httpx` where it starts (`HTTPXClientInstrumentor`), and leaves the module as it is. The key is in a header, never in an address a span records, and a visit is sent outside the request's trace: its span is a trace of its own, and nothing the site keeps in the trace, such as its user, goes along.
- **The key must stay out of access logs too.** It travels as the Basic user name, which nginx's default log format writes (`$remote_user`): leave that out in front of LuxAnalytics.
- **Leave both routes out** of anything that counts the site's visits on its server, and out of a cross-site request check that asks for a token: the beacon has none. One that reads the `Origin` can stay.
- **A DSN that leaked is replaced from the website's panel** (New DSN). The one before it stops working at once: visits are not counted until the site's settings hold the new one. The website keeps its history.
- **Development is a website of its own,** with its own hosts and DSN, so its visits are never among the real ones.

**2. Which pages.** The server decides, once per page. The page gets nothing where `may_count` says no. Where it says yes it gets a mark, `<meta name="lx-beacon">`, so that the code behind "accept" knows the page too, and the script only for a visitor who agreed. An error page is a page: a mangled sign-in link answers 404, and its path still holds the secret, so look for the word that marks one anywhere in the path, and read it from `request.scope["path"]`: `request.url.path` ends at an encoded `?` or `#`. Leave out a path that holds either, or a `%` that is left after decoding: in `/reset%3Ftoken=…` the query is part of the path, and would be sent with it.

**A product whose addresses hold ids** names its pages by route instead: with `LuxAnalytics(..., pages_by_route=True)`, `/stations/42/wind` is sent as its route, `/stations/{station_id}/{page}`. A file is `/static/{file}`, and an address no route answers `/{unknown}`. A name holds nothing of the address, so an id, a token or a customer's name in one stays with the site. Campaign tags (`utm_*`) and the site's own host are sent as they are. Behind a prefix, names are without it. Pages the module cannot tell apart are all `/{unknown}`: those of `app.frontend()`, of an app on a host of its own (`app.host()`), and those a middleware serves at another address than their route's, such as `/de/pricing`. Leave it out on a public site, where `/blog/how-to-prune` is what you want to read. See [ADR-007](adrs/007-a-product-names-its-pages-by-route.md).

**A screen with nobody at it,** such as a kiosk or a display on a wall, is no visitor. Where the site has one, give `LuxAnalytics(...)` `is_screen`, a function that answers `True` for a page such a screen asks for. The script then sends only which pages were up and for how long, once an hour, and the Web page shows them in a card of their own: how many screens were on each day, and the hours of each page. They are no visitors and make no visits. The function answers `True` or `False`: with anything else no page is counted, and the site's log says so. `may_count` and `has_consent` are asked for a screen as for any page: its random id needs the same yes, which the person who sets it up can give. See [ADR-008](adrs/008-a-screen-is-not-a-visitor.md).

Match the admin area by its place in the path, not as a word: `/people/administrator` is a page like any other. Where a page counts or not by who is asking, such as an admin, do not count one that is answered before the site has looked, as some 404s are. A signed-out visitor's page is not one of those.

What a page gets depends on the visitor's answer, so no shared cache may keep it: one visitor's yes would be served to the next. Send `Cache-Control: private, no-cache` with every page.

The decision holds for one full load. A site that swaps the body and keeps the `<head>` (`hx-boost`, a client-side router) keeps the tag of the page before, and the script counts the new path. htmx also keeps copies of pages in the browser, where Back can show a question that is answered by now: `historyCacheSize: 0` in its configuration keeps none. Make every link and form that leads to or from a page that may not be counted load it in full (`hx-boost="false"`).

A file's path is sent when it is downloaded. Put a download's secret in the query, which is not, or leave out the page that links to it.

**3. The site's own tests.** Counting is off in them while the DSN is empty. To test with it on, name a fake LuxAnalytics, and go back after:

```python
from collections.abc import Iterator

import httpx
import pytest

from site_app import luxanalytics


@pytest.fixture
def visits() -> Iterator[list[httpx.Request]]:
    """Counting is on, and what the site passes on is in this list."""
    passed_on: list[httpx.Request] = []

    def analytics(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            passed_on.append(request)
        return httpx.Response(204)

    dsn = "https://key@analytics.example.com/api/v2/web/1/events"
    luxanalytics.connect(dsn, httpx.MockTransport(analytics))
    yield passed_on
    luxanalytics.connect("")
```

The client in such a test sends the consent cookie, and its address is a real one: with Starlette's `TestClient`, `TestClient(app, client=("203.0.113.7", 1))` where the installed version takes `client`. Its own `testclient` is no address, so nothing would be passed on.

**4. The visitor's choice.** Copy [app/static/js/beacon-consent.js](../app/static/js/beacon-consent.js), unchanged, and load it on every page. When the visitor's answer is saved, and not before, send the document one of three events: `analytics-accepted`, `analytics-declined`, or `analytics-withdrawn` for one who had agreed before. An HTMX site sends it from its answer (`HX-Trigger`); another calls `document.dispatchEvent(new Event("analytics-accepted"))`. Why each event does what it does is in step 3 of the next section, and steps 4 and 5 there are the same for every site.

To check it, open `/_lx/b.js`, which answers with the script, then a page, and look at **Events** for the website. A visit without a country has no location file or the wrong address; no visit at all is a post the site did not send, for want of a yes or of a valid visitor address, and its own log names the second; or a host missing from the website's list, another website's DSN or a website that is not active, and then LuxAnalytics logs a warning that says which.

## Setting up a site from its proxy

**1. The proxy.** Two locations in the site's nginx server block. `PROJECT_ID` is the website's, and `analytics.example.com` the LuxAnalytics host (one of its `ALLOWED_HOSTS`).

```nginx
# Docker's own DNS, asked again while nginx runs: with a literal host in proxy_pass, nginx does not
# start while LuxAnalytics is down, and keeps its old address after a deploy.
resolver 127.0.0.11 valid=10s ipv6=off;
set $luxanalytics luxanalytics_app;

location = /_lx/b.js {
    proxy_pass http://$luxanalytics:4000/static/js/beacon.js;
    proxy_set_header Host analytics.example.com;
    proxy_set_header Cookie "";
    proxy_set_header Referer "";
    proxy_set_header Authorization "";
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_hide_header Set-Cookie;
    proxy_hide_header Strict-Transport-Security;
    expires 1h;
}
location = /_lx/e {
    client_max_body_size 64k;
    proxy_pass http://$luxanalytics:4000/api/v2/web/PROJECT_ID/events;
    proxy_set_header Host analytics.example.com;
    proxy_set_header Cookie "";
    proxy_set_header Referer "";
    proxy_set_header Authorization "";
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_hide_header Set-Cookie;
    proxy_hide_header Strict-Transport-Security;
}
```

- `Cookie ""` matters: the browser sends the site's own cookies, a signed-in session among them, to every path of the site.
- `Authorization ""` does the same for a site behind a password, such as a staging copy.
- `proxy_hide_header Strict-Transport-Security` matters as much: LuxAnalytics tells browsers to use HTTPS for its own host and every name under it for two years. Passed on, that would bind your site's whole domain, and removing the tag would not undo it.
- `Referer ""` keeps the page's full address, query string included, from leaving the site: the browser adds it to the request by itself.
- `$remote_addr` must be the visitor's address. Behind Cloudflare or another proxy, set `real_ip_header` and `set_real_ip_from` first.
- This nginx's address must be in the LuxAnalytics `TRUSTED_PROXIES`, or every visitor shares one address: one rate limit, one location.
- Do not include a shared proxy file that sets `Host` as well: nginx would send two.

**2. The pages.** In the `<head>` of each page to count:

```html
<script defer src="/_lx/b.js"></script>
```

Leave it out of admin pages and of any page whose **path** holds a secret (a confirm or sign-in link). Query strings are never sent; paths are.

**A screen with nobody at it,** such as a kiosk, needs `data-lx-screen` on its script tag (and on its `lx-beacon` mark, where there is one): only its pages and their hours are then counted.

**3. Consent.** The beacon keeps two random ids in the visitor's `localStorage`, which in many places needs consent. The site decides: print the tag only for a visitor who agreed. When a visitor agrees on the page they are on, add the tag then, and that page and its referrer are still counted. When a visitor withdraws, call `window.lxForget()`: it removes both ids, every open tab on the same host stops counting, and a page printed before the withdrawal does not start again. On a page without the tag, do the same by hand:

```js
localStorage.removeItem("lx_visitor");
localStorage.removeItem("lx_session");
localStorage.removeItem("lx_screen");
localStorage.setItem("lx_withdrawn", "1");
```

A visitor who declines and never agreed has nothing to withdraw: store nothing for them, the mark included. Treat a decline as a withdrawal only where `window.lxForget` exists or one of the ids is in storage. [beacon-consent.js](../app/static/js/beacon-consent.js) does all of this.

A browser keeps storage per host. A site that answers on more than one (`example.com` and `www.example.com`) should redirect to a single one, or run these steps on each: a withdrawal on one host is unknown to the other.

When the visitor agrees again, remove the mark before adding the tag: `localStorage.removeItem("lx_withdrawn")`.

**4. Naming what matters (optional).** Links to other sites, downloads and forms sent are recorded by themselves. Of a followed link only the other site's host and the name are kept, so ten links to GitHub read alike: name every link that leaves the site. Put the name on the element, or call the function from the site's own code:

```html
<a href="https://apps.apple.com/app/id123" data-lx-action="App Store">Get the app</a>
<form data-lx-action="Newsletter">…</form>
```

```js
window.lxAction?.("Signed up");
```

Call it once the page has loaded: the tag is `defer`, so the function does not exist yet for a script inside the page. On a thank-you page, wait for the document:

```html
<script>
  document.addEventListener("DOMContentLoaded", () => window.lxAction?.("Signed up"));
</script>
```

A name is stored as written, up to 100 characters: never put a person's details in one.

**5. Leaving yourself out.** In each browser you use, open the site and run `localStorage.setItem("lx_ignore", "1")` in the browser's console, on a page with the tag or without. Nothing that browser does on that host is counted from the next page on. `localStorage.removeItem("lx_ignore")` counts it again. A site can put the same behind a button of its own with `window.lxIgnore?.()` and `window.lxIgnore?.(false)`, where the tag is.

## Location

Country, region and city come from a local file in MaxMind format. Without one, visits are stored with no location.

1. Set `GEOIP_DB_PATH=/geoip/city.mmdb` in the env file and deploy.
1. `make geoip` (`make prod-geoip` in production) downloads [DB-IP City Lite](https://db-ip.com/db/download/ip-to-city-lite) into the `luxanalytics_geoip` volume and restarts the app. Run it again each month: DB-IP publishes a new file early in it. A download that fails leaves the file in place as it was.

The file is free under CC BY 4.0, which asks for a credit link to DB-IP where the data is shown; the Web page has it. It is read into memory once per start, so allow the app its size in memory. Any other MaxMind-format city file works the same: put it in the volume.

The visitor's address is looked up in memory. LuxAnalytics neither stores nor logs it (its rate limits count a keyed hash of it for a minute); the web server in front of it may keep an access log of its own.

## What is recorded

`POST /api/v2/web/{project_id}/events` takes one visitor's batch of 1 to 20 events and answers 204 with no body. A site's server also sends the website's key as the Basic user name, with an empty password, and the visitor's address in `X-Visitor-Address` ([ADR-006](adrs/006-a-sites-server-may-speak-for-its-visitors.md)). The schema is in [openapi.json](../openapi.json) (`WebEventBatch`).

| Sent as      | Stored as          | Holds                                                                                                       |
| ------------ | ------------------ | ----------------------------------------------------------------------------------------------------------- |
| `view`       | `screen_viewed`    | `status` (HTTP, where the browser reports it); on a page load, `referrer_host` and `utm_*`                  |
| `leave`      | `page_left`        | `visible_ms`, `scroll_pct`, and for a page load `ttfb_ms`, `load_ms`, `fcp_ms`, `lcp_ms`, `inp_ms`, `cls`   |
| `link`       | `link_clicked`     | `link_host`, `label`                                                                                        |
| `download`   | `file_downloaded`  | `file` (the path), `label`                                                                                  |
| `form`       | `form_submitted`   | `label`                                                                                                     |
| `action`     | `action_performed` | `label`                                                                                                     |
| `rage_click` | `rage_clicked`     | `element` (such as `button`), `label`                                                                       |
| `error`      | `script_failed`    | `error_type`, `file` (the script's path, or another site's host), `line`                                    |
| `shown`      | `screen_shown`     | `shown_ms`: how long the page was up on a screen with nobody at it, an hour at most. Stored without a visit |

Every one also holds `screen` (the path), `view_id`, `host` (of the page) and `beacon_version` (rises when a definition changes).

- **Visitor:** the random id, stored as `device_id`. A browser that refuses storage has a new one on every page: its batches say `visitor_kept: false`, and its events carry `visitor_not_kept`. **Visit:** `session_id`, shared by the site's tabs and ended by 30 idle minutes.
- **A page hidden more than once sends a `leave` each time.** `visible_ms` counts since the last one, so add them up; the timings are the latest known, so take the largest. A stretch over an hour is left out. A page first seen after it was painted, as in a background tab, has no `lcp_ms`. `view_id` ties them together.
- **`scroll_pct`** is the deepest part of the page that was in view, so a page that fits the window is 100. Leaves of one `view_id` repeat it: take the last. It is missing where it could not be read, as on a page left by Back before it was touched. A site that scrolls a panel inside a page of fixed height does not report how far the panel was scrolled.
- **A `form`** is one the browser let the visitor send. The site may still refuse it, and a site that stops a form to check it and then sends it again counts it twice. Closing a dialog is none.
- **A `rage_click`** is a fourth click on one element within a second, by a pointer and not by a script or a held key. A custom element (a name with a hyphen) has none unless what was clicked inside it can be seen. A page load reports at most five.
- **What a visitor does is sent within two seconds,** several events to a post, or at once when they leave the page.
- **An `error`** is reported once per type and place, five at most in a page load. One the site handled is not. Its type is one that browsers define, such as `TypeError`; anything else that was thrown is `Error`. It neither begins a visit nor keeps one alive.
- **An `error`** before the script has loaded, or in a browser extension, is not reported.
- **From the request:** browser, operating system and device type, read from the user agent, and the location. `platform` is `web`.
- **Never recorded:** a user id, the address, query strings (but `utm_*`), fragments, page titles, the referrer beyond its host, a link's address or text, a form's fields, an error's message ([ADR-004](adrs/004-a-website-records-what-visitors-do.md)).

| Status | Meaning                                                                                                           |
| ------ | ----------------------------------------------------------------------------------------------------------------- |
| 204    | Accepted. Also the answer to a crawler or a script, whose events are dropped.                                     |
| 403    | The `Origin` is not one of the website's hosts.                                                                   |
| 404    | No active website has this project id.                                                                            |
| 400    | The body is not JSON, or the key came without one valid `X-Visitor-Address`.                                      |
| 401    | An `Authorization` header was sent, and its key is not this website's.                                            |
| 413    | The body is over 64 KB.                                                                                           |
| 422    | A field is missing or malformed. Nothing of the batch is stored.                                                  |
| 429    | Over an ingest limit ([event-format.md](event-format.md)).                                                        |
| 503    | The website's visits are being rebuilt or a person erased. Nothing was stored; the beacon does not send it again. |

## Reading the numbers

Select the website in the dashboard's app menu. The **Web** page shows its visits, **Journey** how visitors move between its pages, and **Events** each event as it was stored.

- **All websites.** With All Apps selected, the Web page lists every website with its visits.
- **Filters.** Click a referrer, page, country or any other row to see only the visits it counts; click it again, or its tag at the top, to undo it. Filters add up, and a filter picks **whole visits**: filtering on `/pricing` shows everything those visitors looked at.
- **Days.** Pick a time range, or whole days (UTC) with **From** and **to**. Clicking the chart picks the days under the pointer.
- **Where visitors leave.** The flow chart on Journey ends in **Left the site**: the band from a page is the visits that ended there. A link followed to another site is recorded as an action of the visit; closing the tab is not told apart from it.
- **Visits.** The visits behind the figures are listed below them, and each opens to its pages and actions in order. **Visits** at the top lists them all.
- **Links.** The address holds the website, the range and the filters, so any view can be bookmarked. A web server's access log keeps addresses too, a filtered page path among them.

| Figure                 | Means                                                                                                                    |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| Visitors               | Different visitor ids in the time range                                                                                  |
| Returning visitors     | Those with more than one visit by the end of the range, as far back as events are kept. The others are **new**           |
| Visits, bounce rate    | Different visit ids, and the share of them with a single page view                                                       |
| Entry and exit pages   | The first and last page of each visit                                                                                    |
| Referrers, campaigns   | Visits by how they arrived: the host and the `utm_*` tags of their first page view                                       |
| Places, browsers, etc. | Visits, by their first page view                                                                                         |
| Acted, did something   | The share of visits that followed a link to another site, downloaded a file, sent a form or did something the site names |
| Pages not found        | Visits by the pages they asked for that answered 404 or 410                                                              |
| Time on page           | The median of the time a page view was visible. A page that never reported being left is not measured                    |
| Page timing            | The 75th percentile, coloured by the bounds of [Web Vitals](https://web.dev/articles/vitals)                             |

- **A browser that keeps no id** would be a new visitor on every page. Its page views count as page views and in the pages' views, and make no visitor, no visit and no step in a journey; the page says how many there were.
- **A long path** is cut to 500 characters, so pages that differ only after that are counted as one.
- **What visitors did** knows up to 20 different things of each visit, the first by name. All of them count as actions.
- **The period before** is as long as the range and ends where it begins; a day still running is compared with as much time before it. There is no comparison when the website was not yet counted, or its events are already deleted, for part of that period. Shares change in points (`pts`), the other figures in percent.
- **The chart under a filter** counts a visit's page views at the time the visit began, because that is when a filter picks it.
- **A filter leaves out browsers that keep no id**, because they have no visit to pick.
- **A visit or page view across the start of the time range** belongs to the range it began in, whole. Its time is the server's when its first event arrived.

## Limits of the numbers

- A page can keep no secret, so anyone can post made-up visits. The host check and the rate limits bound that; they do not prevent it.
- A crawler that runs scripts and names an ordinary browser is counted.
- A visitor is a browser, not a person. Clearing data, a private window or another device makes a new one, and Safari removes the ids after 7 days without a visit, so returning visitors are a minimum.
- Visitors who block scripts or decline are not counted.
- Location is approximate, and a VPN's is the VPN's.
