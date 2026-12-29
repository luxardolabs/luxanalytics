# LUXANALYTI-221

Heads-up for whoever runs a website that sends its visits from its own server with the guide's example (`docs/web-analytics.md`): that server needs `anyio` 4.16.0 or later. An earlier one can leave a connection open when connecting to LuxAnalytics takes as long as the time limit. LuxAnalytics itself needs no step.
