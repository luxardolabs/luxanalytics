# Adding LuxAnalytics to a website

Read this when a website's own app is to count its visits. It says what to build, in what order, and how to prove it works. The contract and the code are in [web-analytics.md](web-analytics.md): read "Setting up a site from its own app" there, then steps 3 to 5 of the section after it. Where the two differ, that guide wins.

## What you build

Three files copied from this repository, and three small functions of the site's own. An operator sets one secret, and the site is counted. Nothing in front of the app changes.

| Part                                                                | Does                                                                                        |
| ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| [luxanalytics.py](../scripts/website/luxanalytics.py)               | Serves the script at `/_lx/b.js`, passes posts to `/_lx/e` on, says what a page gets.       |
| [luxanalytics_head.html](../scripts/website/luxanalytics_head.html) | Puts the mark and the script in a page's `<head>`.                                          |
| [beacon-consent.js](../app/static/js/beacon-consent.js)             | Starts counting on "accept", and stops and forgets on "withdraw".                           |
| One setting                                                         | `LUXANALYTICS_DSN`, from the website's panel. Empty means off: no tag, and nothing is sent. |
| `visitor_address(request)`                                          | The address the site's own trusted-proxy code finds, or `None`.                             |
| `may_count(request)`                                                | Whether this page may be counted.                                                           |
| `has_consent(request)`                                              | Whether this visitor agreed to analytics, and the yes still holds.                          |

**Copy the files unchanged.** They are [MIT](../scripts/website/LICENSE), not under this repository's license. A site on another framework writes the same from the Python file, which says why each limit is there. If a FastAPI site has to change one, the file is wrong: correct it here.

## Ask the owner

What to track is the site owner's decision, so settle it before anything is built. Go through the site first: list its pages and its real buttons, forms and links, and what each would tell. Then send the owner one proposal to approve, with a recommendation for each of these:

1. **What they want to learn.** The rest follows from it: which pages bring people in, what people use once they are in, where they give up.
1. **Which pages count, and which do not.** Count every page unless there is a reason not to. In a product with sign-in, the signed-in pages are most of it. Name each group of pages left out, and why.
1. **Whether it has screens with nobody at them,** such as kiosks or displays on a wall. Propose whether to count them, and how the site knows one (`is_screen`): they are shown apart, by the hours each page was up.
1. **Who is asked, and when,** in a product with sign-in: the consent question at sign-up or at the first sign-in after it, and for a screen when someone sets it up. A yes is recorded with the account, and the page's cookie follows it on each browser.
1. **What a page is called.** A product whose addresses hold ids, tokens or customers' names sends each page by its route (`pages_by_route=True`): `/stations/{station_id}/{page}`. Show the owner the names, and which pages would share one.
1. **Which actions get a name.** A page view says that a page was opened, not that anything came of it. Propose the handful that matter to the business, such as "Signed up", "Invited a user" or "App Store", each with the button or form it is on.
1. **Whether their own visits count,** and their team's and the admin area's.
1. **How long** visits are kept (the website's **Retention**), and how long a visitor's answer lasts.
1. **The words** of the consent question and of the privacy text below.

Say what it cannot tell them as well: it counts browsers that agreed, and never which person or customer did something. Build what the owner approved, and put the approved list in the site's own docs, where the next change starts from it.

## Before you start

- [ ] The owner has approved what is tracked ([Ask the owner](#ask-the-owner)).
- [ ] The operator has made the website in LuxAnalytics (Manage Apps, New App, type **Website**) with every host its pages are served from: the one a visitor ends up on, not one that redirects there. To check, post `{}` to the website's events endpoint with `Origin: https://<host>` and an ordinary browser's `User-Agent`: 422 is a listed host, 403 one that is not. Development is a website of its own, with its own DSN.
- [ ] Its App ID was chosen with care, because it cannot be changed: the product's name and `-web`, the same on every LuxAnalytics server ([Naming your apps](../README.md#naming-your-apps)). Where one server holds both, development needs an ID of its own, such as `-web-dev`: an ID is used once, a deleted website's too.
- [ ] The DSN is in the site's env file, one for each environment. It is a secret, so it is not in the repository, a page, a log or a chat.
- [ ] The site has Python 3.11 or later, Starlette 0.35 or later and `httpx` with `anyio` 4.16.0 or later, as dependencies of the app itself and not of its tests alone.
- [ ] You know where the site records consent, and what it shows a visitor who has not answered. A site that asks nothing yet builds the question first: see [The question](#the-question).
- [ ] The website's **Retention** in LuxAnalytics is what the site's policy says. A website with none of its own follows the server's, which can be "Kept for ever".
- [ ] The site's container can reach the LuxAnalytics host, in development too: a proxy in front of it may refuse an address it does not know with a 403.

## Build it

1. **The module.** Copy it, pass the three functions in, include its router in the outermost app before the site's own routes and mounts, and close it when the app stops, as the guide shows. `visitor_address` is the part to get right: behind a proxy, `request.client` is the proxy, and every visitor would look like one.
1. **The DSN.** The module checks its shape at the start and never repeats it. Settings code that checks it as well must not print the value either, and an admin page that lists settings masks it.
1. **The routes' surroundings.** Leave `/_lx/e` out of a cross-site check that asks for a token, because the script has none. Leave both routes out of any visit count the site already keeps. Every limit on a body, the proxy's and the app's own, lets `/_lx/e` take 64 KB. The limit of 120 posts a minute for each visitor is in the module, and LuxAnalytics has its own of 100 for each address (`RATE_LIMIT_REQUESTS`). An office behind one address is one visitor to both, and a page opened and left is two posts: about 50 pages a minute for the whole office, past which pages go uncounted.
1. **The content policy.** `connect-src 'self'` needs no change. `script-src` must allow a script from the site's own domain. With `'strict-dynamic'` it does not, whatever else it lists: the tag has no nonce. `require-trusted-types-for 'script'` stops the consent file from adding it.
1. **The tag.** Give every template `luxanalytics.tag(request)` as `luxanalytics_tag`, and include `luxanalytics_head.html` in the `<head>` of every layout, the error pages' too. A page with it depends on the visitor's answer, so it stays out of any shared cache (a CDN, a proxy's page cache): send `Cache-Control: private, no-cache` with every page.
1. **Pages to leave out.** The ones the owner left out, such as the site's own admin area (by its place in the path: `/people/administrator` is not in it) or what its own team opens. Where that depends on who is asking, a page that is answered before the site has looked, as some 404s are. A signed-out visitor's page is not one of those. And always any page whose path holds a secret, such as a confirm, unsubscribe or sign-in link. That includes the 404 a mangled link gives: its path still holds the secret, so look for the word anywhere in the path and in any case, in `request.scope["path"]` (`request.url.path` ends at an encoded `?` or `#`). Leave out a path that holds a `?`, `#` or `%` as well: a mangled `/reset%3Ftoken=…` has its query in the path. A page that links to a download whose path holds a secret is one too, because a downloaded file's path is sent. Query strings are never sent, but paths are. Links and forms that lead to or from these pages load in full: `hx-boost` or a client-side router keeps the tag of the page before (`hx-boost="false"` on the link or form). With htmx, set `historyCacheSize` to 0: it keeps copies of pages, where Back can show a question that is answered by now.
1. **Consent.** Load the consent file on every page, and send it `analytics-accepted`, `analytics-declined` or `analytics-withdrawn` when the visitor's answer is saved. The server tells the last two apart: it is a withdrawal when the recorded answer was yes.
   - A first decline stores nothing. There is nothing to withdraw.
   - `has_consent` is asked for every page and every post, so its cookie is sent to the whole site (`Path=/`). It is true for a recorded yes alone. No answer, an unreadable one and an older one are all a no.
   - Visitors who agreed to an earlier policy did not agree to this one. Keep the policy's version with the answer, and ask again, while the DSN is set, those who answered an earlier one.
1. **Names.** `data-lx-action="App Store"` on every link to another site: only the host and this name are kept, so without one every link to GitHub reads alike. For a form that succeeded, call `window.lxAction?.("Newsletter sign-up")` from its success answer. Never put a person's details in a name.

## The question

For a site that has never asked. What the law wants differs from place to place, so the site's owner decides; this is what LuxAnalytics needs and what most sites do.

- **Who is asked:** every visitor without a current answer, on any page that may be counted. Nothing is counted until they say yes, and the site works the same either way.
- **The question:** what is counted and why in one or two sentences, and a link to the privacy page.
- **Two buttons of equal weight,** such as "Accept" and "Decline": the same size, style and number of clicks. Closing the question, scrolling and silence are no yes.
- **Changing the answer:** a link on every page, in the footer, that opens the question again. Saying no later is as easy as saying yes was.
- **The record:** one cookie that holds the answer and the policy's version and nothing about the visitor, readable by the server (`HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`). Six months is a common term; then the visitor is asked again. Say it in the cookie policy.
- **The route that saves it** is a public POST that refuses another site's: it answers 403 when the `Origin` is not the site's own. A browser sends `Origin: null` with a plain form on a site whose `Referrer-Policy` is `no-referrer`: take that one when `Sec-Fetch-Site` is `same-origin`, or send the answer with htmx or `fetch`. Without that, a page anywhere can send a yes the visitor never gave. A check that every route has a sign-in needs an exception for it, for `/_lx/b.js`, `/_lx/e` and the consent file, as a row in `[allowlist].auth_public` where luxarch guards the site. That row is the owner's to approve.

## What not to build

- **No timing, scroll, click or error code.** The script measures all of it.
- **Do not forward** cookies, the `Referer` or the browser's own `Authorization`.
- **Do not pass on** LuxAnalytics' answer or its headers.
- **Do not remove** a tracker the site already has. Run both for about two weeks and compare. They will not agree exactly, because this one counts only browsers that run scripts and visitors who agreed. Taking the old one out is the operator's decision.

## Privacy text

The site's policy says what is recorded before the tag is on a page. Fit these to the site and have its owner read them. They describe what the software does, and are not legal advice.

For the privacy policy, if the visitor accepts analytics:

- Two random IDs kept in your browser, one for the browser and one for the visit.
- The pages you view, how long and how far you read them, and how fast they load.
- Links you follow to other sites, files you download, forms you send (never what you type in them), and buttons we have named.
- Repeated clicks, script errors, and pages that were not found.
- The website or campaign that brought you here.
- Your browser, operating system and type of device, your screen size, language and time zone.
- Your approximate location (country, region and city), worked out from your IP address. LuxAnalytics does not store the address.

For the cookie policy:

- `lx_visitor` and `lx_session` (local storage): random IDs that count visitors and visits, the second with the time you were last active. They have no expiry date, and are removed when you withdraw consent or clear your browser's data.
- `lx_withdrawn` (local storage): remembers that you withdrew consent. It is not set if you never agreed.

The policy also needs what this page cannot know: who runs the site and how to reach them, the reason the site relies on (here, consent), what rights a visitor has and how to use them, the consent cookie itself, and any statistics the site keeps of its own. Check every sentence about the site against its code before it is published.

Also say how long visits are kept. That is the operator's setting ([ADR-001](adrs/001-events-are-kept-for-a-set-time.md)), and backups hold deleted visits until they expire.

## Prove it works

The module's own tests are here (`tests/test_site_sender.py`): what is passed on and what never is, the limits, and LuxAnalytics being down, slow, broken or refusing. The site tests what it filled in:

- [ ] With no DSN there is no tag.
- [ ] With an answer to an earlier policy, a post from a tab that still has the script sends nothing.
- [ ] Without consent, with an answer to an earlier policy, on a page the owner left out, and on a page or a 404 whose path holds a secret, there is no tag.
- [ ] A post reaches LuxAnalytics (a fake one: the guide has the fixture) with the visitor's own address behind the site's proxy, and a forged `X-Forwarded-For` does not change it.
- [ ] The route that saves the answer refuses a post with another site's `Origin`, and stores nothing.
- [ ] The site's cross-site check lets a visitor's post through, and its own visit count leaves both routes out.
- [ ] On a product: after opening a page of each kind, **Pages** lists routes (`/stations/{station_id}/{page}`) and no id, token or customer's name.
- [ ] The DSN and its key are in no page, answer or log line, an admin's settings page included.

In a browser, on development:

- [ ] Accept on a page: that page is counted, with where the visitor came from.
- [ ] Decline without having accepted: `localStorage` holds nothing of LuxAnalytics.
- [ ] Withdraw: counting stops in every open tab, and both IDs are gone.
- [ ] The website's **Events** page in LuxAnalytics shows the pages, and its **Web** page shows a visit. A development network's private address has no country.

An automated browser is not counted, and nothing says so: the script does not start where `navigator.webdriver` is true, and LuxAnalytics answers 204 to a headless browser's user agent and drops its post. A browser test that expects a visit sets both as an ordinary browser has them.

If nothing arrives, open `/_lx/b.js`: a 404 or a page of the site means that a route or mount of its own comes before the module's router. Open it signed out as well: a sign-in page there means that visitors who are not signed in are never counted. Then look in the site's own log: without a valid visitor address the module sends nothing and says so there, and without a yes that holds it sends nothing and says nothing. A page without the mark has one of three reasons: the DSN is empty, the router is not in the outermost app (the log says so), or `may_count` did not answer `True`: any other value, a truthy one too, is a no. Otherwise the host is missing from the website's list, the DSN is another website's, or the website is not active, and LuxAnalytics logs a warning that says which.

## Hand back

When it runs, write down what the next site needs to know: what the owner was asked and chose, the three functions as this site filled them in, anything in the three files that had to change and why, and anything here that was wrong or missing. Corrections to the files, this page and the guide belong in this repository.
