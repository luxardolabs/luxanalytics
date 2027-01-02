# ADR-008: A screen with nobody at it is counted by what it shows, and is not a visitor

- **Status:** Accepted
- **Build status:** Built
- **Date:** 2027-01-02
- **Deciders:** Luxardo Labs
- **Related:** [ADR-002](002-what-is-collected-and-what-never-is.md), [ADR-004](004-a-website-records-what-visitors-do.md), [ADR-005](005-a-website-keeps-a-row-per-visit.md), [web-analytics.md](../web-analytics.md)

## Context

A kiosk or a display on a wall opens a website's pages with nobody at it. One that changes its page every 30 seconds makes 2,880 page views a day, in a visit that never has 30 idle minutes. Ten of them bury what people do.

What an operator asks of them is another question: how many are on, and what they show, for how long.

## Decision

**1. The site says which pages are on a screen.** `is_screen` answers for each page, as `may_count` does. Nothing is guessed from a browser or a pattern of use, and a site without screens leaves it out.

**2. A screen makes no page view, visit or visitor.** Its script sends the time each page was up: no clicks, errors, timings, referrer, language or screen size. As with every post, the server adds the browser's name and, where it is set up, the approximate location. It is stored under an event name of its own, without a visit, so no figure about people can hold it.

**3. The time is added up in the browser and sent once an hour,** from one page to the next. A screen that loses its power loses what it had not sent. A machine that slept showed nothing.

**4. A screen has the same random id a browser has,** to tell how many there are. It is under the same consent: `has_consent` is asked for it as for any page, and `lxForget()` removes it.

**5. `is_screen` answers `True` or `False`.** Any other answer counts nobody and says so in the site's log: taken for a no, it would count a kiosk as a person.

What a site configures: whether it has screens, and which pages are on one.

## Consequences

- The Web page has a card for screens: how many were on each day, and the hours each page was shown. Filters pick visits, so the card is hidden while one is set.
- A screen's events are in the stored daily total of events, and not in its visitors or visits.
- It needs a LuxAnalytics that knows the `shown` event: an older one refuses the post, and those hours are not counted.
- The list of devices, where an operator looks at every app's together, has each screen as one.
- A dashboard that someone leaves open all day at their desk is a person's page, and is counted as one. One on a wall is a screen, if the site says so.

## Alternatives considered

- **Count a screen as a visitor, with a device type of its own.** Rejected: each figure would need a filter to be about people, and the one that is forgotten is wrong.
- **Send each page as it changes.** Rejected: thousands of posts a day for each screen, to say how its playlist is set.
- **Leave screens out.** Rejected: whether they are on, and what they show, is what their owner pays for.
