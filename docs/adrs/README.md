# Architecture Decision Records

MADR format. An ADR is binding: cite it in code (`# See ADR-001`). To change a decision, write a new ADR that supersedes the old one; do not quietly build the other way.

LuxAnalytics is open source, so each ADR says what an operator can configure, and what is fixed for everyone and why.

| #                                                       | Decision                                                                     | Status   | Built |
| ------------------------------------------------------- | ---------------------------------------------------------------------------- | -------- | ----- |
| [001](001-events-are-kept-for-a-set-time.md)            | Events are kept for a time the operator sets; daily totals are kept for good | Accepted | Yes   |
| [002](002-what-is-collected-and-what-never-is.md)       | What is collected, what never is, and who decides on consent                 | Accepted | Yes   |
| [003](003-a-website-serves-its-own-beacon.md)           | A website serves the beacon from its own domain                              | Accepted | Yes   |
| [004](004-a-website-records-what-visitors-do.md)        | A website records what visitors do and what goes wrong, by name and place    | Accepted | Yes   |
| [005](005-a-website-keeps-a-row-per-visit.md)           | A website keeps a row per visit and per page view, made from its events      | Accepted | Yes   |
| [006](006-a-sites-server-may-speak-for-its-visitors.md) | A site's own server may name its visitor's address, with the website's key   | Accepted | Yes   |
| [007](007-a-product-names-its-pages-by-route.md)        | A product with customers names its pages by route, and its ids stay with it  | Accepted | Yes   |
| [008](008-a-screen-is-not-a-visitor.md)                 | A screen with nobody at it is counted by what it shows, and is not a visitor | Accepted | Yes   |
