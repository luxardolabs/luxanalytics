# ADR-001: Events are kept for a time the operator sets; daily totals are kept for good

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2026-12-26
- **Deciders:** Luxardo Labs
- **Supersedes:** the 2026-10-08 ruling that events are never deleted (LUXANALYTI-13)
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md)

## Context

An operator publishes a privacy policy, and most say how long analytics data is kept. Privacy law such as the GDPR expects a limit without naming a number. A server that cannot delete makes any such promise false.

The reasons to look back are few: compare this month with the same month last year, and see a trend over years. The first needs 13 months of events. The second needs totals, not people.

This is open source. Every operator has a policy of their own, and some have a reason to keep everything.

## Decision

**1. Retention is a setting, in two levels.**

| Setting                | Value                        | Meaning                                  |
| ---------------------- | ---------------------------- | ---------------------------------------- |
| `EVENT_RETENTION_DAYS` | unset                        | Keep every event                         |
|                        | a number of days, 30 or more | Delete events older than that            |
| An app's own retention | empty                        | Use the server's                         |
|                        | `0`                          | Keep every event of this app             |
|                        | a number of days, 30 or more | Delete this app's events older than that |

Under 30 is refused at startup and in the form: a typo must not empty a database. An app that was deleted keeps its own setting, and events whose app was never registered follow the server's.

**2. The recommended value is 397 days,** which is 13 months, a leap day included. `.env.example` sets it, so a new install starts with it.

**3. An upgrade never deletes anything by itself.** The code's own default is to keep everything. An existing install that sets nothing keeps everything, and says so in its log once per start. Deleting begins only when the operator writes a number.

**4. The operator can look first.** The dashboard's Data page shows, per app, how many events are past their retention and how old the oldest is, for the current settings or for a number being tried. It changes nothing. The daily pass first runs ten minutes after a start, so a wrong number can still be taken back.

**5. Totals before deletion.** A day's totals per app (events, visitors, visits, and the top pages or screens) are stored before that day is deleted, and kept for good. They hold no visitor, device, user or session id. A page's path or a screen's name can itself carry a name or a private link, so only one that three or more visitors opened that day is stored. That counts ids, not people: a browser that refuses storage is left out, because it has a new id on every page, but one person on three devices, or in three private windows, still counts as three. Leave the beacon off pages whose path is a secret. A day whose totals are not stored is not deleted.

**6. Age is measured from `received_at`,** the server's clock. A device's own clock can be wrong by years. Days are deleted whole, in UTC, so that their totals are whole: an event goes in the first daily pass after all of its day is past the retention, at most two days after it is itself.

**7. A device not seen within the retention is deleted with its last events.**

**8. One person can be erased at any time.** On the Data page an operator can delete every event and device row of one device, visitor or user id, in one app or in all. It also lists the other ids on the same events, because events from before a sign-in carry the device's id and no user's. Totals already stored stay, because they name no one.

## Consequences

- An operator can keep the promise their policy makes, and answer an erasure request.
- Session details, journeys and per-user pages reach back only as far as the retention. Long trends come from the totals.
- A deletion cannot be undone except from a backup, and backups hold deleted events until they expire (14 days with the bundled backup service; one you make yourself never does). A policy should say so. Restoring a backup brings back the people erased since it was taken: erase them again.
- Erasing by id works only for an id the person can give. An anonymous visitor whose browser has lost its id cannot be found, by them or by the operator.

## Alternatives considered

- **Delete after 13 months by default, in the code.** Rejected: an upgrade would destroy a self-hoster's history without being asked.
- **One setting for the whole server.** Rejected: a server often holds apps with different policies.
- **Remove the ids and keep the events.** Rejected: free-form properties and a run of events can still point to a person, and the totals already answer the long questions.
- **Drop monthly partitions instead of deleting rows.** Not needed at today's volume, and it cannot give two apps different retention.
