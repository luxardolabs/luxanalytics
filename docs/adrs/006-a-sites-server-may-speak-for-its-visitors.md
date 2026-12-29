# ADR-006: A site's own server may name its visitor's address, with the website's key

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2026-12-27
- **Deciders:** Luxardo Labs
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-003](003-a-website-serves-its-own-beacon.md), [web-analytics.md](../web-analytics.md)

## Context

A website passes the beacon's posts on from its own domain (ADR-003). Where its app does that, every visitor's posts come from one address, the app's. Counted by that address, all of them share one place and one rate limit, and a busy site stops its own visits.

The address a proxy forwards is believed only from the proxies in `TRUSTED_PROXIES`, each named by its fixed address. An app in a container has none, and a range would let anything inside it choose its own address.

## Decision

- **The website's key says who is speaking.** The site's server sends it as the Basic user name, and the visitor's address in `X-Visitor-Address`. Beside the right key that address is used for the location and for every limit the post meets.
- **A wrong key is refused** (401), and so is a right one without exactly one valid address (400). Counting the post by the server's address would look as if it worked.
- **The request limit runs before the database is asked,** so it believes the keys it knows, each on its own website's endpoint alone: every active website's, read when the app starts, after a change in Apps and once a minute, and any the endpoint has since found right. A key it refuses is forgotten. Any other post is counted by the address it came from. Each process remembers for itself, so a key replaced through one is believed by another's limit for up to a minute; the endpoint refuses it at once.
- **The key is judged first.** A post that a visitor made to be refused, with another `Origin` say, is still counted by that visitor's address, so nobody can spend the server's budget for the others.
- **The key opens this endpoint alone.** The SDK's event routes refuse a website's key, so nothing goes around what ADR-002 keeps out, a user id among it.
- **The key replaces no other check.** The `Origin` must still be one of the website's hosts, and the limits per visitor and per website still hold.
- **Nothing more is kept.** The address is not stored or logged, as ADR-002 promises.
- **Without a key nothing changes:** a site may use its proxy instead.

What an operator configures: which of the two a site uses. The website's panel shows its DSN, which is its key and its endpoint in one line.

## Consequences

- A site is set up in its own app, with one secret setting, and no proxy in front of it changes.
- A website's DSN is a secret, unlike its project id. Whoever holds it can name any address, and so go around the limits per address for that one website; the limit per website still bounds the events they can store. Its panel replaces it, and the one before it is refused from then on. A mobile app's DSN has no such action: it is inside released builds.
- A website made through one process is known to another within a minute, or from its first accepted post on, which is counted by its server's address.
- A proxy that logs the Basic user name logs the key: nginx's default format does.

## Alternatives considered

- **Trust the address ranges of the container network.** Rejected: any container in them could name any address.
- **Trust `X-Forwarded-For` beside the key.** Rejected: proxies in between add to it, so the endpoint could not tell the visitor from a hop.
- **Raise the request limit for a server that has a key.** Rejected: every visitor would still share one place, and one of them could use up the rest's.
