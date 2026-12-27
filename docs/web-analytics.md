# Web analytics

LuxAnalytics counts the visits to your own websites: pages, visitors, where they came from, their browser, how they move through the site, and how long pages take to load and are looked at.

A website is an app of type **Website** (Apps, New App). It names the hosts its pages are served from, and events from any other host are refused. Its panel shows the script tag and the events endpoint used below.

## Setting up a site

The site serves the beacon from its own domain, so a `connect-src 'self'` content policy needs no change and no cross-origin request is made.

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

**3. Consent.** The beacon keeps two random ids in the visitor's `localStorage`, which in many places needs consent. The site decides: print the tag only for a visitor who agreed. When a visitor agrees on the page they are on, add the tag then, and that page and its referrer are still counted. When a visitor withdraws, call `window.lxForget()`: it removes both ids, every open tab on the same host stops counting, and a page printed before the withdrawal does not start again. On a page without the tag, do the same by hand:

```js
localStorage.removeItem("lx_visitor");
localStorage.removeItem("lx_session");
localStorage.setItem("lx_withdrawn", "1");
```

A browser keeps storage per host. A site that answers on more than one (`example.com` and `www.example.com`) should redirect to a single one, or run these steps on each: a withdrawal on one host is unknown to the other.

When the visitor agrees again, remove the mark before adding the tag: `localStorage.removeItem("lx_withdrawn")`.

**4. Naming what matters (optional).** Links to other sites, downloads and forms sent are recorded by themselves. To tell one from another, name it on the element, or call the function from the site's own code:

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

1. Download and unpack [DB-IP City Lite](https://db-ip.com/db/download/ip-to-city-lite) (MMDB), updated monthly and free under CC BY 4.0, which asks for a credit link to DB-IP where the data is shown.
1. Mount it read-only into the app container and set `GEOIP_DB_PATH` to its path there.
1. Restart the app. The file is read into memory once per start, so allow the app its size in memory, and restart again after each update.

The visitor's address is looked up in memory. LuxAnalytics neither stores nor logs it (its rate limits count a keyed hash of it for a minute); the web server in front of it may keep an access log of its own.

## What is recorded

`POST /api/v2/web/{project_id}/events` takes one visitor's batch of 1 to 20 events and answers 204 with no body. The schema is in [openapi.json](../openapi.json) (`WebEventBatch`).

| Sent as      | Stored as          | Holds                                                                                                     |
| ------------ | ------------------ | --------------------------------------------------------------------------------------------------------- |
| `view`       | `screen_viewed`    | `status` (HTTP, where the browser reports it); on a page load, `referrer_host` and `utm_*`                |
| `leave`      | `page_left`        | `visible_ms`, `scroll_pct`, and for a page load `ttfb_ms`, `load_ms`, `fcp_ms`, `lcp_ms`, `inp_ms`, `cls` |
| `link`       | `link_clicked`     | `link_host`, `label`                                                                                      |
| `download`   | `file_downloaded`  | `file` (the path), `label`                                                                                |
| `form`       | `form_submitted`   | `label`                                                                                                   |
| `action`     | `action_performed` | `label`                                                                                                   |
| `rage_click` | `rage_clicked`     | `element` (such as `button`), `label`                                                                     |
| `error`      | `script_failed`    | `error_type`, `file` (the script's path, or another site's host), `line`                                  |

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
| 400    | The body is not JSON.                                                                                             |
| 413    | The body is over 64 KB.                                                                                           |
| 422    | A field is missing or malformed. Nothing of the batch is stored.                                                  |
| 429    | Over an ingest limit ([event-format.md](event-format.md)).                                                        |
| 503    | The website's visits are being rebuilt or a person erased. Nothing was stored; the beacon does not send it again. |

## Reading the numbers

Select the website in the dashboard's app menu. The **Web** page shows its visits, **Journey** how visitors move between its pages, and **Events** each event as it was stored.

- **All websites.** With All Apps selected, the Web page lists every website with its visits.
- **Filters.** Click a referrer, page, country or any other row to see only the visits it counts; click it again, or its tag at the top, to undo it. Filters add up, and a filter picks **whole visits**: filtering on `/pricing` shows everything those visitors looked at.
- **Days.** Pick a time range, or whole days (UTC) with **From** and **to**. Clicking the chart picks the days under the pointer.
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
