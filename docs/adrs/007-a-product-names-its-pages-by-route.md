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

**1. The site's server names the page before anything leaves it.** With `shown_params`, the module replaces each address in a visitor's post with the route that answers it: `/stations/{station_id}/wind`. LuxAnalytics, its script and what it stores are the same for every site.

**2. A value is hidden unless the site names its parameter.** `shown_params={"page"}` shows which page of a station was opened, and never which station. A parameter added later is hidden until someone decides otherwise.

**3. An address that no route answers is sent as `/{unknown}`.** A mangled sign-in link still holds its secret. The site's own log has the address.

**4. So is what a directory of files holds:** a download or a script is `/static/{file}`. Whether a directory is open to everyone, or a file in it exists, is not in the route.

**5. When two routes could have answered, no value is shown.** A form's answer stays at the form's address, which a more general page can match too.

**6. A post whose pages cannot be named is dropped.** Passing it on would pass on what this exists to keep back.

What a site configures: whether its pages are named by route at all, and which parameters are shown. Without `shown_params` an address is sent as it is, which suits a site whose pages are public.

## Consequences

- Pages of a product can be compared and counted, and there are as many as there are routes.
- "Pages not found" says how many there were, not which. A download or a script error says the directory, not the file: name a download that matters with `data-lx-action`.
- Only addresses are named. A campaign tag is sent as the link had it, and a visit says which of the site's hosts it was on, so a product with a host for each customer tells the customer by it.
- What a customer does cannot be looked up by customer. That belongs in the product's own database.
- A site that sets `shown_params` later has both kinds of names for the time it overlaps.
- It needs the site's own server. A site set up from its proxy sends its addresses as they are.

## Alternatives considered

- **The page carries its name, and the script sends it.** Rejected: a move without a page load changes the address and not the name, and the address would be in the browser's post all the same.
- **LuxAnalytics replaces what looks like an id.** Rejected: a customer's name in an address looks like any other word, and by then it has left the site.
- **A list of names to hide.** Rejected: the parameter nobody thought of would be sent.
