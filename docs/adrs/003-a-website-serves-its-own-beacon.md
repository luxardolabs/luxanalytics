# ADR-003: A website serves the beacon from its own domain

- **Status:** Accepted
- **Build status:** Built (LUXANALYTI-203)
- **Date:** 2026-12-26
- **Deciders:** Luxardo Labs
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-006](006-a-sites-server-may-speak-for-its-visitors.md), [web-analytics.md](../web-analytics.md)

## Context

A website is stored as an app: a browser is a device, a page view is a screen view, and the same journeys and dashboards read both. Reaching the server is what differs. A page can keep no secret, `sendBeacon` sends no `Authorization` header, and a site with a strict content policy (`connect-src 'self'`) refuses to post to another domain.

## Decision

- **The site passes two paths on** to LuxAnalytics, from its app or its proxy: the script and the events. The browser sees one origin, so the site's content policy is unchanged and no CORS rule is opened.
- **What belongs to the site is removed on the way.** On its own domain the browser attaches the site's cookies, its password and the page's full address, and they must never reach the analytics server. The other way, LuxAnalytics' own cookies and HTTPS policy must not reach the site's visitors.
- **A browser sends no credential.** The endpoint takes events only for an active app of type Website, and only when the `Origin` is one of the hosts registered for it. That stops one site's pages from writing into another's, not a script that forges the header. Rate limits bound what a forger can add. A site's own server can send the website's key, and what that adds is [ADR-006](006-a-sites-server-may-speak-for-its-visitors.md).
- **It is a new `/api/v2` route.** `/api/v1` is the released SDK's and does not change.
- **The script is one file with no dependency,** so a site passes on one path and audits one file.
- **Crawlers are dropped, and answered as if they were not,** so nothing teaches one how to be counted.

What an operator configures: the paths, the hosts, the pages that carry the tag, and the consent in front of it.

## Consequences

- Setting up a site takes two routes in its app, or a change to its proxy, as well as a script tag.
- A hosted site whose app and proxy its owner cannot change cannot use the beacon.
- Numbers can be forged by anyone who tries. Nothing that matters should be decided on them alone.

## Alternatives considered

- **Post straight to the analytics domain.** Rejected: every site would have to widen its content policy, and more blockers would stop it.
- **Count page views on each site's server.** Rejected: it cannot see page timing or time on page, and every site would need code of its own.
- **Google Analytics.** Rejected: visitors' data would go to a third party, and it adds nothing for a site that runs no advertising.
