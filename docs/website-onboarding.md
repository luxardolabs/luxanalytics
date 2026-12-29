# Adding LuxAnalytics to a website

Read this when a website's own app is to count its visits. It says what to build, in what order, and how to prove it works. The contract and the code are in [web-analytics.md](web-analytics.md): read "Setting up a site from its own app" there, then steps 2 to 5 of the section after it. Where the two differ, that guide wins.

## What you build

One small module in the site's app, a plugin: an operator sets one secret, and the site is counted. Nothing in front of the app changes.

| Part                | Does                                                                                        |
| ------------------- | ------------------------------------------------------------------------------------------- |
| One setting         | `LUXANALYTICS_DSN`, from the website's panel. Empty means off: no tag, and nothing is sent. |
| `GET /_lx/b.js`     | Serves the script from the site's own domain.                                               |
| `POST /_lx/e`       | Passes a visitor's post on, with the key and the visitor's address.                         |
| One template helper | Prints the tag on a page that may be counted, for a visitor who agreed.                     |
| The consent hook    | Starts counting on "accept", and stops and forgets on "decline" or "withdraw".              |

**Keep it reusable.** The next site should copy the module unchanged. Everything that belongs to one site goes in through three small functions, and no host, path or product name is written in the module:

- `visitor_address(request)`: the address the site's own trusted-proxy code finds.
- `may_count(request)`: whether this page may be counted.
- `has_consent(request)`: whether this visitor agreed to analytics.

## Before you start

- [ ] The operator has made the website in LuxAnalytics (Manage Apps, New App, type **Website**) with every host its pages are served from. Development is a website of its own, with its own DSN.
- [ ] Its App ID was chosen with care, because it cannot be changed: the product's name and `-web`, the same in development and production ([Naming your apps](../README.md#naming-your-apps)).
- [ ] The DSN is in the site's env file, one for each environment. It is a secret, so it is not in the repository, a page, a log or a chat.
- [ ] The site's `httpx` brings `anyio` 4.16.0 or later.
- [ ] You know where the site records consent, and what it shows a visitor who has not answered.

## Build it

1. **The routes.** Start from the guide's code and fit it to the site's structure. `visitor_address` is the part to get right: behind a proxy, `request.client` is the proxy, and every visitor would look like one.
1. **The limits.** Give `/_lx/e` the site's own rate limit, 120 a minute for each visitor. Leave it out of a cross-site check that asks for a token, because the script has none. Leave both routes out of any visit count the site already keeps.
1. **The content policy.** `connect-src 'self'` needs no change. `script-src` must allow a script from the site's own domain.
1. **The tag.** `<script defer src="/_lx/b.js"></script>` in the `<head>`, decided on the server, once per page: the DSN is set, `may_count` and `has_consent` are true. Mark a page that may be counted, so the code behind "accept" knows it too.
1. **Pages to leave out.** Admin and preview pages, and any page whose path holds a secret, such as a confirm, unsubscribe or sign-in link. Query strings are never sent, but paths are.
1. **Consent.**
   - Accept: remove `lx_withdrawn` from `localStorage`, then add the tag to the page the visitor is on, if it may be counted.
   - Decline or withdraw: call `window.lxForget()` where it exists. Elsewhere remove `lx_visitor` and `lx_session`, and set `lx_withdrawn` to `1`.
1. **Names, where they help.** `data-lx-action="App Store"` on a link that matters. For a form that succeeded, call `window.lxAction?.("Newsletter sign-up")` from its success answer. Never put a person's details in a name.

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
- Your browser, operating system and type of device.
- Your approximate location (country, region and city), worked out from your IP address. LuxAnalytics does not store the address.

For the cookie policy:

- `lx_visitor` and `lx_session` (local storage): random IDs that count visitors and visits. They have no expiry date, and are removed when you withdraw consent or clear your browser's data.
- `lx_withdrawn` (local storage): remembers that you withdrew consent.

Also say how long visits are kept. That is the operator's setting ([ADR-001](adrs/001-events-are-kept-for-a-set-time.md)), and backups hold deleted visits until they expire.

## Prove it works

In the site's own tests:

- [ ] With no DSN there is no tag, and a post sends nothing.
- [ ] Without consent, on an admin page and on a page whose path holds a secret, there is no tag.
- [ ] A post is forwarded with the key, the `Origin`, the `User-Agent` and the visitor's own address, and without cookies or the `Referer`.
- [ ] The visitor's address is right behind the site's proxy, and a forged `X-Forwarded-For` does not change it.
- [ ] LuxAnalytics being down, slow or refusing still gives the visitor a 204, and the page is unaffected.
- [ ] A body over 64 KB gets a 413, and a visitor over the limit a 429.
- [ ] The DSN and its key are in no page, answer or log line.

In a browser, on development:

- [ ] Accept on a page: that page is counted, with where the visitor came from.
- [ ] Withdraw: counting stops in every open tab, and both IDs are gone.
- [ ] The website's **Events** page in LuxAnalytics shows the pages, and its **Web** page shows a visit. A development network's private address has no country.

If nothing arrives, the host is missing from the website's list, the DSN is another website's, the website is not active, or there was no valid visitor address. LuxAnalytics logs a warning that says which.

## Hand back

When it runs, write down what the next site needs to know: the module's path, its three functions as this site filled them in, every place it had to differ from the guide and why, and anything here that was wrong or missing. Corrections to this page and the guide belong in this repository.
