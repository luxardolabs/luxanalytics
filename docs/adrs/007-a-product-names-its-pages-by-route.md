# ADR-007: A product with customers names its pages by route, and its ids stay with it

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2027-01-01
- **Deciders:** Luxardo Labs
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-006](006-a-sites-server-may-speak-for-its-visitors.md), [web-analytics.md](../web-analytics.md)

## Context

A public site's addresses are its pages: `/blog/how-to-prune` is worth reading in a list. A product's addresses name its customers: `/stations/42/wind`, `/auth/magic/<token>`. Kept as they are, each customer is a page of their own, no page can be compared with another, and a customer's id, or a link that signs them in, is in the analytics.

Every visit passes through the site's own server (ADR-003, ADR-006), and that server knows its routes.

## Decision

**1. The site's server names the page before anything leaves it.** With `pages_by_route=True`, the module replaces each address in a visitor's post with the route that answers it: `/stations/{station_id}/{page}`. LuxAnalytics, its script and what it stores are the same for every site.

**2. A name is the site's own code and nothing else.** No part of an address is ever in it, with no setting to show one. So the promise does not depend on how a site names its parameters, on what a visitor types, or on which route was found.

**3. What no route answers is `/{unknown}`,** and a file below a mounted directory is `/static/{file}`. The site's own log has the addresses.

**4. A post whose pages cannot be named is dropped.** Passing it on would pass on what this exists to keep back.

What a site configures: whether its pages are named by route. Without it an address is sent as it is, which suits a site whose pages are public.

## Consequences

- Pages of a product can be compared and counted, and there are as many as there are routes.
- Pages that share a route share a name. Give one that matters a route of its own, or name what is done there with `data-lx-action`; the same goes for a download.
- "Pages not found" says how many there were, not which.
- What a customer does cannot be looked up by customer. That belongs in the product's own database.
- Only addresses are named. A campaign tag is sent as the link had it, and a visit says which of the site's hosts it was on, so a product with a host for each customer tells the customer by it.
- A site that turns it on later has both kinds of names for the time it overlaps.
- It needs the site's own server. A site set up from its proxy sends its addresses as they are.

## Alternatives considered

- **The page carries its name, and the script sends it.** Rejected: a move without a page load changes the address and not the name, and the address would be in the browser's post all the same.
- **LuxAnalytics replaces what looks like an id.** Rejected: a customer's name in an address looks like any other word, and by then it has left the site.
- **Show the values of parameters the site names, such as `page`.** Built, attacked twice and removed: one name is harmless in one route and an id in another, and an address that is not there, or that a form, a file or another app answers, was sent under it.
