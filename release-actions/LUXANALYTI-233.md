# LUXANALYTI-233

- Tell operators in the release notes that a website may now count its screens with nobody at them (docs/adrs/008): for each, a random id, the pages it showed and for how long. A privacy policy that lists what is collected needs that line when a site turns it on.
- Tell operators that a person's page left open for days is now a visit for each day, so visits can rise without more use. The script's version is 2.
- A site turns `is_screen` on only after this release is live: an older LuxAnalytics refuses what a screen sends.
