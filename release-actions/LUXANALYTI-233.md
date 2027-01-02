# LUXANALYTI-233

- Tell operators in the release notes that a website may now count its screens with nobody at them (docs/adrs/008): for each, a random id, the pages it showed and for how long, the browser's name and, where it is set up, the approximate location. A privacy policy that lists what is collected needs that line when a site turns it on.
- A site turns `is_screen` on two hours after this release is live, or later: an older LuxAnalytics refuses what a screen sends, and an older script, kept for an hour by the site and another by the browser, counts a screen as a person.
