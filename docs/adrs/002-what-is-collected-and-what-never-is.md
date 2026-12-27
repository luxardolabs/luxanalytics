# ADR-002: What is collected, what never is, and who decides on consent

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2026-12-26
- **Deciders:** Luxardo Labs
- **Related:** [ADR-003](003-a-website-serves-its-own-beacon.md), [ADR-004](004-a-website-records-what-visitors-do.md) (what a website records beside page views), [event-format.md](../event-format.md), [web-analytics.md](../web-analytics.md)

## Context

An operator has to describe in a privacy policy what this software does. They can only do that if it is written down, is the same in every release, and does not depend on reading the code.

Counting returning visitors needs an id that lasts. That holds for a phone and a browser alike, and consent rules cover both.

## Decision

**1. An id is used, and it is called an id.** Apps send a hash made from the vendor identifier, kept in the Keychain, so it outlives a reinstall. Websites use a random id kept in the browser. Both are pseudonymous. Neither is "no identifier", and a policy should not say so.

**2. Fixed for everyone, with no setting to turn it off:**

- the sender's address is never stored or logged: it is used for rate limits, which count a keyed hash of it, and, for a website, for the approximate location;
- no advertising id;
- a website's query strings (but `utm_*` tags), fragments, page titles and full referrers are never sent, and are cut on the server if they arrive;
- a website visitor's id belongs to one site: it cannot follow a person from one site to another;
- a website sends no user id: its endpoint has no credential, so anyone could write into a named user's profile.

These have no setting because a promise that depends on a flag is not one an operator's visitors can rely on.

**3. Set by the operator:**

| Choice                       | How                                                          |
| ---------------------------- | ------------------------------------------------------------ |
| How long events are kept     | [ADR-001](001-events-are-kept-for-a-set-time.md)             |
| Whether visitors are located | `GEOIP_DB_PATH`; unset means no location                     |
| Which pages are counted      | The site leaves the script tag out                           |
| Whether a user id is sent    | An app passes one; none is sent by default. A website cannot |

**4. Consent belongs to the app or site, not to this software.** The host knows its users, its law and its policy. LuxAnalytics gives it the means: the SDK can be switched off, its queue emptied and its id reset, and the beacon does nothing until the site adds it and forgets on `lxForget()`, in every tab of that host and for pages printed before. A switch in a host's settings must show the real state and act at once.

**5. Personal data is kept out by the sender.** Event properties are free-form, so the server cannot know what is personal. The SDK offers redaction; the contract tells senders to use it.

## Consequences

- An operator can copy this ADR's facts into a policy, and they stay true across releases.
- Returning visitors on a website are a minimum: a browser forgets its id sooner than a phone does.
- A change to what is collected needs a new ADR and a line in the release notes, because operators' policies depend on it.

## Alternatives considered

- **Identify a website visitor by a daily hash of address and browser, storing nothing.** Rejected: it works differently from the apps, loses returning visitors, and still processes personal data.
- **A consent banner built into the beacon.** Rejected: the site already has one, or a law of its own to follow, and two would disagree.
- **A setting to store addresses.** Rejected: it would make every statement above conditional.
