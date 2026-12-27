# ADR-005: A website keeps a row per visit and per page view, made from its events

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2026-12-26
- **Deciders:** Luxardo Labs
- **Related:** [ADR-001](001-events-are-kept-for-a-set-time.md), [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-004](004-a-website-records-what-visitors-do.md)

## Context

Every question about a website is about visits: where they came from, what they looked at, how they ended. An event knows only itself, so answering from `events` means putting every visit together again on each page load. Filtering, comparing two periods and listing visits would each repeat that work.

Measured with made-up data on one machine, 150,000 page views and as many departures in 50,000 visits: everything the Web page asks for took 6.5 seconds from events and 2.0 seconds from rows. Counting visits went from 871 to 22 milliseconds, and visitors who came back from 307 to 43.

## Decision

**1. Two tables beside `events`, for websites only.** `visits` holds one row per visit: how it arrived, its first and last page, how much was done, and the names of up to 50 different things done. `page_views` holds one row per view of a page: its time visible and its timings. Both have typed columns.

**2. The events stay the source.** The rows hold nothing the events do not say, and can be written again from them at any time with `python -m app.scripts.rebuild_visits`. A new question can be answered for the past as far back as events are kept. Two things come back from the events that are left: a visit or page view that crossed the last midnight retention deleted, until the next daily pass, and a visit deleted with an erased person's, where some of its events did not carry their id.

**3. They are written in the same transaction as the events.** A dashboard never shows an event without its visit. Every column is a sum, a smallest, a largest, or what the first or last event says, so late events, repeated ones and two posts at once give the same row. While a website's own rows are rebuilt, or a person in it is erased, a post to it waits for a second at most and is then refused with a 503; no other app's posts wait. The beacon does not send a refused post again, so rebuild a large website at a quiet hour.

**4. A visit or a page view belongs to the time it began,** by the server's clock. It is in one period only, so two periods can be compared.

**5. They go when the events go.** The retention of ADR-001 deletes them with the day they began, and erasing a person deletes their visits and page views. If a visit's events carry more than one person's id, erasing one of them deletes the whole visit.

**6. Nobody can add to another visitor's page view by repeating its id.** The row's key holds the visitor and the visit too.

There is nothing for an operator to configure.

## Consequences

- Each post from a page costs about 2 milliseconds more to store.
- The rows take about a quarter of the space the events do, on top of it.
- A new column needs a migration and a rebuild.
- Mobile apps are not affected: their pages read `events`.

## Alternatives considered

- **More indexes on `events`.** Rejected: an index finds events faster, and the visits must still be put together.
- **Put a visit together again from its events at each post.** Rejected: one very long visit would cost more with every page.
- **A materialized view refreshed on a schedule.** Rejected: figures would lag, and each refresh reads every event.
- **A separate analytics database.** Rejected: a second server to run and back up, for a volume PostgreSQL answers in milliseconds.
