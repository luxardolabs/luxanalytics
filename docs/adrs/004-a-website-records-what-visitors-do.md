# ADR-004: A website records what visitors do and what goes wrong, by name and place only

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2026-12-26
- **Deciders:** Luxardo Labs
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-003](003-a-website-serves-its-own-beacon.md), [web-analytics.md](../web-analytics.md)

## Context

Page views say how many people came, not whether the visit led to anything, or whether the page worked for them. What is not collected cannot be filled in later.

The leading web analytics and digital experience monitoring tools (Plausible, Google Analytics 4, Datadog RUM) collect much the same set beside page views. Matching it means an operator finds what they expect, under definitions already in use.

## Decision

**The beacon also records:**

| What             | Kept                                                  | Definition follows                                   |
| ---------------- | ----------------------------------------------------- | ---------------------------------------------------- |
| Link to a site   | The other site's host                                 | Plausible, GA4: a link to another host               |
| Download         | The file's path on this site                          | Plausible and GA4's file types                       |
| Form sent        | The name the site gave it                             | GA4: a form submitted                                |
| Action           | The name the site gave it                             | Plausible's custom event                             |
| Rage click       | The kind of element                                   | Datadog: over three clicks in a second, by a pointer |
| Script error     | Its type, and the script and line it was in           | Datadog, without the message and stack               |
| Page view, extra | HTTP status, the site's host, how far it was scrolled | Plausible: 404 pages, scroll depth                   |
| First paint      | Milliseconds                                          | First Contentful Paint                               |

**Still never sent, for everyone and with no setting:** a link's address or text, a form's fields, anything typed, an error's message, a search term, and all that [ADR-002](002-what-is-collected-and-what-never-is.md) names. The other tools collect some of these. An address, a message or a search can hold a name or a private link, and an operator could not then say what is kept.

**An error is something the page did, not the visitor.** It neither begins a visit nor keeps one alive. Code can throw anything, a person's record included, so its type is kept only when it is one that browsers define.

**A site's own people can leave themselves out.** `lxIgnore()` marks one browser, and nothing it does is counted. The mark is separate from a visitor's withdrawal, so a new consent does not remove it.

**Each batch says which version of the definitions it was measured by.** When one changes, the version rises.

What an operator configures: which elements and forms are named (`data-lx-action`), and which browsers are left out.

## Consequences

- An operator's privacy policy must say that clicks, downloads, forms sent and errors are counted.
- A name is written by the site and shown as written. Putting a person's details in one is the site's mistake to avoid.
- A script error is reported without its message: it says where to look, not what was said.

## Alternatives considered

- **Record every click.** Rejected: most mean nothing, and an element's text can be private.
- **Free-form properties on an action.** Rejected for now: they are where personal data gets in, and a name answers the question asked. They can be added without changing what is stored.
- **Session replay and heatmaps.** Rejected: they record the page a person saw and what they did in it.
