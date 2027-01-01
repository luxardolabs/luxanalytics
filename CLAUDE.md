# CLAUDE.md

This file provides guidance to Claude Code when working with this repository.

<!-- luxarch:claude-pointer asset v19 - DO NOT edit this marker line; it is how repo.claude_pointer_present knows your copy is current. Re-emit with `luxarch --emit claude-pointer`. -->

## How to work here (fleet conduct — read the standard, not just this block)

**`luxarch --doc FLEET-AGENT-CONDUCT-STANDARD` — read it in full before your first change.** It is the one home for *how* agents work in this fleet. This block is a pointer plus the handful of rules that get broken most; it is not a summary and does not replace reading it.

**`luxarch …` is a Docker image, not a host command.** Run `luxarch --doc X` as `docker run --rm -v <checkout>:/repo -w /repo <image> --doc X`, where `<checkout>` is the absolute path of the checkout you are in, written out (your issue's worktree when you are in one: inside a worktree Claude Code refuses a mount computed at run time, such as `"$PWD"`), and `<image>` is the Makefile's pinned `LUXARCH` image (set from `LUXARCH_VERSION`). There is no host install, and the pinned version is the one this repo's rules and docs match. `luxlint …` and `luxaudit …` are the same, with `LUXLINT` and `LUXAUDIT`.

**Which agent are you?** In a repo that hosts a luxios app (a nested `apps/ios/` with its own `CLAUDE.md`, beside the backend), there are two agents. If this machine has no Docker (`command -v docker` prints nothing), you are that app's agent: read its `CLAUDE.md` first, follow the iOS reading below, and leave the root guard gates (`make check`, the luxarch, luxlint and luxaudit images) to the backend agent. Never look for a Docker binary to install.

**Run `/fleet-start` at the start of every session and after every compact.** It rehydrates from LuxPM and restates the session rules.

**Report the result, not the mountain.** No "heavy", "multi-hour", "the big one", no narrating difficulty. Done + next in one line, with numbers.

**Decide; do not hand back a menu.** Whether to ask the owner is decided by the **class of action**, never by how confident you feel:

- **Ask** — deleting anything; changing scope; a deferral/allowlist/exemption; publishing outward (pushing another repo, a force-push, a history rewrite); a genuine product fork where the choice is taste, not correctness.
- **Do it** — aligning code to a ratified standard or a guard red; anything you have evidence for that is reversible in one commit. The standard already decided; say what you did.
- **Work what you find.** A finding you can fix is fixed in that change, with its test; the only other routes are `/escalate` for another repo's guard or emitted asset and, when it is the owner's call, its own issue filed at once `on_hold` with `waiting_on: "owner: <the question?>"`; never filed `todo` for later, `dropped`, a stated limit, a self-parked `on_hold` or left in chat (the conduct standard, "Work what you find; never defer it").

**Your mandate is one objective unless the owner, or this repo's orchestrator session for them, delegates a queue.** It ends delivered (through `/wrap-up`), blocked, or with a decision needed: report it, then stop. "Continue", "do it" and "yes" grant nothing new (the conduct standard, "Mandate and completion").

**Under a queue mandate, work the guard reds in `luxarch --plan` order. Never ask which family or sweep is next.** The order is decided. An escalation covers ONE site: its family keeps going.

**Check one rule or one file with a targeted run, never a filtered full scan.** `luxarch --rule <id>` runs only the matching rules (exact or substring, repeatable). `luxarch --path <file>` (repeatable: name every file you touched in one run) runs only the per-file rules, on those files alone, in seconds, and says how many whole-tree rules it left out; `--rule <id> --path <file>` shows one rule's sites in that file. The whole repo's per-rule counts are in `.luxarch-status.json` (`make status`). A full scan piped into `grep`, `head` or `tail` is denied by the emitted `targeted-guard-run` hook.

**An owner hold is exactly as wide as the owner said.** "Hold off on X" excludes X and nothing else. It is not permission to pause, ask, or check in about anything outside X. Skip the held family, say so in one line, and keep burning down the rest.

**Under a queue mandate, end every turn that worked guard reds with `reds: N (was M)`**, plus the held families by name. A queue turn that ends on a question while N > 0, outside an ask-class, is the failure this block exists to stop.

When you do ask: **one decision per message**, the evidence that makes it answerable, your recommendation stated as one, and a question answerable in one word. **A recommendation that ends in a menu is not a recommendation** — if you rejected the alternatives, re-offering them asks the owner to redo your analysis.

**Use the fleet skills; don't improvise the procedure.** `/fleet-start` to open a session. `/wrap-up` before you call anything done (tests you saw fail before the fix, every red in touched files, docs, gate, LuxPM closed out, all with evidence). `/adversarial` to have an independent agent attack a change touching auth, tenancy, data, money, secrets or deploys. `/pin-bump` to upgrade the guards. `/escalate` when a guard is wrong. `/release` to cut a release.

**You touched it, you own it.** Edit a file for any reason and it has a mypy, ruff or luxarch red: fix every one in that file, not just yours. Never spend time proving a red predates you; fix it. Test what you changed first. **Before fixing any mypy red, read `luxlint --playbook mypy-sweep` in full.**

**Align or escalate; never route around.** A guard red is fixed by changing the code, or escalated to the guard maintainer as genuinely wrong. Never by an exemption, a `# noqa`, a deferral, or a local config. Verification is not authorization: proving something is unreferenced does not license deleting it.

**Search LuxPM for a file before you change it to clear a red.** `luxpm_list_issues(path="<path>", project=<this repo's project>, sort_by="sequence_id", sort_order="asc", limit=100)` (the `edit-history` hook reads its result and names the next page's call when there is one; on a LuxPM without `path`, `search="<path>"` with every hit read), then `git log -- <file>`. A site that is on hold for someone else (the owner, another agent, a maintainer), in another agent's work, or under an open escalation is skipped and named, never changed. A red moved to another file, or out of a rule's sight, is not fixed: `/wrap-up` compares the whole repo's per-rule counts.

**Escalations go in THIS repo's LuxPM project** — label `fleet-escalation`, title `[<guard> ESCALATION] …`, self-contained enough to forward whole. **Search LuxPM for an existing issue first** (and comment on it if found); filing a new one is pre-authorized. **Never a GitHub issue** — there is no fallback. The maintainer sweeps the label across every project and picks it up where you filed it.

**A red stays RED while its escalation is open.** The fleet does not gate CI on red. A lit red is honest; a silenced one is a lie you will inherit.

**Commit as `luxardolabs`** using the global git config, and never `git -c user.email=…`. No AI attribution in commit messages.

## Project Overview

**LuxAnalytics** — Production analytics event collector API for iOS apps. FastAPI + PostgreSQL + Redis, with a Tailwind/HTMX dashboard. Runs on OVH at `analytics.luxardolabs.com`.

## Architecture

```
Router → View Service (DashboardViewService) → Core Service (AnalyticsCoreService) → CRUD → DB
```

- **Routers** call view services only — never touch CRUD directly
- **View services** are thin facades that delegate to core services
- **Core services** contain business logic, call CRUD methods
- **CRUD** files are the ONLY place raw SQL or SQLAlchemy queries exist
- **No inline JS** in templates — all JS lives in `static/js/`, HTMX-first
- **Separate routes** for full pages vs HTMX partials — never sniff `HX-Request` headers
- **Slider panels** for detail views — zero modals, zero browser dialogs
- **Jinja2 macros** for all UI components — use them everywhere

## File Naming Convention

All files MUST use these suffixes:

- `_model.py` — SQLAlchemy models
- `_schema.py` — Pydantic schemas
- `_service.py` — Business logic services
- `_view_service.py` — Template-facing view services (if separate from core)
- `_crud.py` — Database queries
- `_router.py` — FastAPI route handlers

## Directory Structure

```
app/
├── api/v1/routers/          # API endpoints (HMAC/DSN auth)
│   ├── events_router.py     # Event ingestion
│   └── stats_router.py      # Stats JSON API
│                            # v1 is the released iOS SDK's API: its bodies never change (openapi/v1.json is the 2026.12.0 contract)
├── api/v2/routers/          # The same routes in the envelope (DataResponse[…]) and the one ErrorResponse
│   └── web_router.py        # Website visits from the beacon (static/js/beacon.js; docs/web-analytics.md)
├── web/routers/             # Dashboard web routes
│   ├── dashboard_router.py  # All dashboard pages + HTMX partials
│   ├── apps_router.py       # App management with slider panels
│   ├── data_router.py       # Retention report, stored totals, erasing one person
│   ├── health_router.py     # /health and /health/ready: the probes, outside the versioned API
│   ├── system_router.py     # /, /set-app-context, /metrics
│   └── auth_router.py       # Login/logout
├── web/
│   ├── web_query.py         # A website page's address (range, days, filters) as a dependency
│   ├── web_page_address.py  # The same address as links: a filter added or taken away, other days, the other pages
│   ├── app_kind.py          # The page's app's kind (mobile, web), for the nav and the website pages
│   ├── templates.py         # Shared Jinja2 templates instance (globals: version, static_version)
│   └── template_filters.py  # Custom Jinja2 filters (from LuxWX)
├── core/
│   ├── config.py            # Pydantic settings
│   ├── auth.py              # Session-based dashboard auth
│   ├── security.py          # HMAC authentication
│   ├── dsn_auth.py          # DSN-based authentication
│   ├── redis_client.py      # Redis connection
│   ├── rate_limiter.py      # Rate limiting
│   ├── logging_config.py    # Fleet stdlib JSON logging (luxarch --emit logging)
│   ├── telemetry.py         # Emitted tracing module (luxarch --emit telemetry): configure_tracing, the span helpers every service uses (create_service_span, record_exception_in_span), redacting exporter
│   ├── instrumentation.py   # The app's instrumentors (SQLAlchemy) + the OTEL settings the tracing module reads
│   ├── timeline.py          # A chart's time buckets: their size for a window, their starts, the empty ones
│   ├── metrics.py           # /metrics body: default registry; db_pool_* gauges set per scrape
│   ├── constants.py         # App constants
│   └── middleware/
│       ├── request_middleware.py   # Logging, rate limit middleware
│       ├── form_body_limit.py      # 64 KB cap on a web route's body, before parsing
│       └── security_headers.py    # CSP, HSTS, X-Frame-Options
├── db/
│   ├── database.py          # Async SQLAlchemy engine + the two session owners (get_db, get_db_context); soft delete installed on the factory
│   ├── db_wait.py           # Emitted (luxarch --emit db-wait): the startup wait (lifespan's first statement) and readiness's database_ready
│   └── soft_delete.py       # Emitted (luxarch --emit soft-delete): SoftDeleteMixin, live_unique, the hook that hides deleted rows (`include_deleted` opts in)
├── models/
│   ├── base_model.py        # Base (canonical naming_convention), UUIDMixin, TimestampMixin; UUIDBaseModel takes the emitted SoftDeleteMixin
│   ├── event_model.py       # Event with promoted columns + properties JSONB
│   ├── device_model.py      # Device table: one row per (app_id, device_id) install, upserted on ingest
│   ├── page_view_model.py   # A website's page view, made from its events (ADR-005)
│   ├── visit_model.py       # A website's visit, made from its events (ADR-005)
│   ├── daily_total_model.py # One app's totals for a day whose events are deleted; names no one
│   ├── enum_model.py        # AppKind: mobile or web
│   └── app_model.py         # App registration (public_id, project_id, kind, a website's hosts)
├── jobs/
│   ├── retention_job.py     # The daily retention pass, started by the lifespan
│   └── website_keys_job.py  # Every minute: the websites' keys the request limit believes (ADR-006)
├── schemas/
│   ├── envelope_schema.py   # Emitted (luxarch --emit api-envelope): DataResponse, ErrorResponse
│   ├── event_schema.py      # Event Pydantic schemas
│   ├── web_analytics_schema.py  # A website's visit summary and journey
│   └── app_schema.py        # App Pydantic schemas
├── crud/
│   ├── event_crud.py        # ALL event queries (raw SQL for analytics)
│   ├── _event_predicates.py # The predicates and expressions the CRUDs share
│   ├── visit_crud.py        # Makes a website's visits and page_views rows from its events
│   ├── web_crud.py          # A website's visitors, visits, pages and page timing, read from those rows
│   ├── device_crud.py       # Device queries with time filtering
│   ├── app_crud.py          # App CRUD
│   ├── retention_crud.py    # What is past its retention, a day's totals, the deletes
│   ├── erasure_crud.py      # Everything held under one person's id
│   └── analytics_crud.py    # Shared analytics query helpers
├── services/
│   ├── core/                          # Business logic, transport-agnostic (*_core_service.py)
│   │   ├── analytics_core_service.py  # AnalyticsCoreService
│   │   ├── web_analytics_core_service.py  # WebAnalyticsCoreService: the Web page's figures, a website's Journey
│   │   ├── event_core_service.py      # EventCoreService: ingest splits metadata → promoted cols + properties
│   │   └── app_core_service.py        # AppCoreService: app management
│   └── views/                         # The web seam: shapes template context (*_view_service.py)
│       ├── navigation_view_service.py # Emitted (luxarch --emit navigation-registry): NAVIGATION, the one list of the bar's links
│       ├── web_view_service.py        # WebViewService: the Web page, its visits and one visit
│       └── dashboard_view_service.py  # DashboardViewService
├── templates/web/             # The fleet-canonical web template root (Jinja loader dir)
│   ├── layouts/base.html    # Unified layout (Tailwind, HTMX, Alpine, Chart.js, ECharts)
│   ├── partials/layout/nav.html  # Top nav with HTMX app dropdown
│   ├── macros/              # The app's own macros, catalogued in partials/settings/components/index.html; tones.html holds every state's colour
│   │   └── library/         # Emitted: the fleet's fields, buttons, navigation and page structure; edit only the skins
│   ├── pages/dashboard/     # Full page templates (10 pages)
│   └── partials/dashboard/  # HTMX content partials + slider panels
├── static/
│   ├── css/input.css        # Tailwind source; app.css is compiled by the image's css stage (gitignored)
│   ├── js/charts.js         # Chart.js + ECharts auto-initializer
│   └── vendor/              # Alpine, HTMX, Chart.js, ECharts
└── main.py                  # FastAPI app factory
```

## Key Commands (Makefile)

### Development

```bash
make dev-deploy       # Build + push this commit (:sha-…), pin TAG in .env.dev, restart the dev stack on DEV_HOST
make dev              # Start with logs (compose up --env-file .env.dev)
make up               # Start detached
make down             # Stop all
make restart          # Restart
make logs             # Tail all logs
make logs-app         # Tail app logs only
make shell            # Bash into app container
make shell-db         # psql into database
make test             # THE suite (luxarch --emit test-block): isolated compose stack (db-test, redis-test), a worker per CPU with its own database and Redis database, branch coverage, ratchet [test].coverage_min. On a host with the fleet's runner (.luxarch-remote/ beside the checkouts) the whole suite runs on a machine rented for the run; make test-fast stays here
make openapi          # Regenerate openapi.json from the code (commit it; a VERSION bump changes it)
make api-contract     # openapi.json is current, and no version breaks its baseline, openapi/v<N>.json (a gate leg)
make db-verify        # Migrate an EMPTY DB to head and diff it against the models
make db-drift         # Compare the dev stack's database with the models, read-only (exit 1 drift, 2 refused; DB_DRIFT_CONTAINER)
make migrate          # Run Alembic migrations
make migrate-create   # Create new migration (interactive)
make smoke-browser    # Chromium over every page of the deployed dev stack, signed out and in, plus tests/browser/journeys.py (luxarch --playbook browser-smoke); `make smoke`, so `make dev-deploy`, ends with it. Needs the git-ignored tests/browser/.env: SMOKE_BROWSER_OPERATOR_USER / _PASSWORD, the dev dashboard's sign-in
make css-watch        # Live stylesheet rebuilds (Node in a throwaway container; app.css gitignored)
make stack-status     # Health check + container status
make backup           # Backup local database
make geoip            # Fetch the month's visitor location file into the dev stack, restart its app (docs/web-analytics.md)
```

### Fleet guards (luxarch · luxlint · luxaudit)

```bash
make check            # THE gate: pins → honest → lint → mypy → test → arch → audit → gitleaks
make onboard-check    # wiring + honesty (NOT green)
make plan             # every arch red, phase-ordered
make status           # regenerate the committed .lux*-status.json files (commit them)
make arch-rule RULE=… / arch-file FILE=… / lint-file FILE=… / mypy-file FILE=…   # scoped re-runs
make format           # the canonical fixer (luxlint --format) — never a bare formatter
make guard-upgrade    # bump every guard pin to latest
```

- Copy `Makefile.local.example` → `Makefile.local` (gitignored): registry hosts, prod node, registry credential.
- Check the guard pins against latest at session start (`make guard-version-check`) and bump if behind.
- Reds stay red: align the code or escalate a wrong guard (`fleet-escalation` issue in LuxPM). Never defer to green.
- Read guard docs from the image: `luxarch --docs`, `--doc <NAME>`, `--playbook <slug>`.

### Build & Registry (emitted image block — `luxarch --emit image-block`)

```bash
make publish-sha      # Build + scan + push this commit as :sha-<commit> (moves the :dev alias)
make release          # Cut VERSION: build + scan + push :$(VERSION), then the GitHub Release (refuses a released VERSION, a dirty tree, an untagged HEAD)
make release-public   # Copy the released :$(VERSION) to ghcr.io/luxardolabs/luxanalytics by digest, rescanned (the public image; prod pulls it)
make version          # Show the version and image refs
```

The private fleet registry (`$(REGISTRY)` in `Makefile.local`) holds every build and the guards; as an open-source app, each release is also copied unchanged (same digest) to GHCR (`$(PUBLIC_REGISTRY)`, `make release-public`), which prod pulls. Deploy tags are immutable: `:$(VERSION)` for prod, `:sha-<commit>` for anything else; `:dev` is an alias nothing pins.

### Production (OVH via jump host)

```bash
make prod-deploy      # The emitted prod-deploy block: pin TAG, send compose.yml + env (as .env), pull, migrate once (PROD_MIGRATE), recreate, wait healthy, verify /health names VERSION
make prod-deploy VERSION=<older> PROD_MIGRATE=   # Roll back to a release that knows the DB's revision (prod-deploy-block releases only)
make prod-migrate-down REV=…  # Stop the app, `alembic downgrade REV` in a throwaway container: first step of a rollback below a migration (README "Rolling back")
make prod-sync        # Send compose.yml and deploy/prod/.env.prod (as .env) to the node; restarts nothing
make prod-release     # release + release-public + prod-deploy (full release)
make prod-health      # FAIL unless every prod container is running and healthy, then the live version
make prod-ps          # Container status on prod
make prod-logs        # Follow production logs
make prod-restart     # Restart app container only
make prod-geoip       # Fetch the month's visitor location file onto the node, restart the app
make prod-stop        # Stop all production containers
make prod-shell       # Bash into prod app container
make prod-shell-db    # psql into prod database
make prod-backup      # Backup prod DB → local backups/
make prod-restore FILE=…  # Restore a dump into prod's EMPTY database (atomic; signs every session out)
make prod-nginx       # Push nginx config + reload
make prod-version     # Show running image version
```

### Typical deploy workflow

```bash
make release && make release-public && make prod-deploy
# or all-in-one:
make prod-release
```

## Technology Stack

- **Python 3.14** with Poetry
- **FastAPI** + **uvicorn** (port 4000)
- **PostgreSQL 18** (async via asyncpg + SQLAlchemy 2.1 — the fleet driver; `pool_pre_ping` stays on, it is what catches stale pooled connections)
- **Redis 7** (rate limiting)
- **Alembic** (migrations)
- **Tailwind CSS** (compiled, not CDN) with orange brand palette (#ffa500)
- **HTMX** + **Alpine.js** (toasts only) — zero inline JS
- **Chart.js** (timelines) + **ECharts** (Sankey, heatmaps)
- **Jinja2** macros from LuxWX

## Brand & UI

- **Orange primary**: `#ffa500` with warm dark surfaces (`#121212`)
- Colors from colorffy flat palette — all custom in `tailwind.config.js`
- Neutral foreground is the semantic token `text-fg`, and muted text is `text-fg-subtle`, the faintest text allowed (4.5:1 on every surface) (`--color-fg`, `--color-fg-subtle` in `input.css`, declared in `.luxarch.toml [color_tokens]`), never a bare `text-white`/`text-gray-*`; white stays only on a fixed brand background (luxarch --playbook design-system)
- **A field, a button or a link list is a call to `macros/library/`**, never raw HTML; a page names a tone (`tone(text, "good")`), never a hue. The decisions and the tokens: `docs/DESIGN.md`
- Slider panels for all detail views, never modals
- `info_box` macro for notices (from `macros/badges.html`)
- `pagination_controls` macro for paged tables (emitted, in `macros/tables.html`; state from `build_pagination()` in the view)
- `time_pills` macro with Alpine.js client-side selection state

## Authentication

- **Dashboard**: Session-based (cookie), configured via `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD`
- **Logout is `POST /logout` and revokes on the server**: each cookie carries the session generation of the one `dashboard_session_state` row (Postgres, `app/crud/dashboard_session_crud.py`); logout advances it, and `get_current_user` refuses a cookie of any other generation (every session: one account). An unreadable database or a missing row refuses sessions (fail closed); startup rewrites a missing row at a random generation. Dumps leave the generation out, and `make restore` / `make prod-restore` sign everyone out. Sessions do not need Redis. FLEET-AUTH-SESSION-STANDARD §2.1
- **A session also carries a keyed mark of the credential that opened it**: changing `DASHBOARD_USERNAME` or `DASHBOARD_PASSWORD` ends every session opened before (§2.5). An htmx request without a session gets a 401 with `HX-Redirect` to the login page; a page gets a 303
- **Every unsafe-method request passes `SameOriginMiddleware`** (`app/core/same_origin.py`, emitted): a cross-site POST is a 403 (login CSRF, §5). Requests without browser headers (the iOS SDK) pass
- **`ALLOWED_HOSTS` is required** (`app/core/trusted_host.py`, emitted): set per `.env.<env>`, no ports, never `*`; the in-container healthcheck (`scripts/healthcheck.py` on `/health/ready`) needs no entry
- **Every request-supplied redirect target** goes through `safe_redirect_target` (`app/core/safe_redirect.py`, emitted), §6
- **API ingest**: HMAC-SHA256 (primary) and DSN/Basic auth (Sentry-style); there is no API-key mode. A website's beacon has no credential: `verify_site` (`app/core/site_auth.py`) checks the project and the `Origin` host. A site's own server may add the website's key, and only then is its `X-Visitor-Address` believed, by the location and every limit (ADR-006, `app/core/site_sender.py`)
- API auth is unaffected by dashboard auth

## Key Technical Notes

- **Decisions are ADRs** in [docs/adrs](docs/adrs/README.md) (MADR), binding, and public: each says what an operator can configure. A change to what is collected, or how long it is kept, needs one
- **Retention** (ADR-001): `EVENT_RETENTION_DAYS` (unset = keep everything) and each app's `retention_days`. `app/jobs/retention_job.py` runs daily inside the app's process, one transaction per app and day: the day's `daily_totals` row, then the delete. Nothing else deletes an event but the Data page's erasure of one person, whose id goes in a form body and never in a URL, a span or a log line
- **Event ingest** splits incoming metadata into per-event device columns (`device_id`, `device_model`, `os_version`, `app_version`, `platform`, `device_type`, `build_number`, `screen_resolution`, `locale`, `timezone`, `is_testflight`) + `properties` JSONB, and upserts the device table (each app install's latest values, keyed on `(app_id, device_id)`: the SDK's device id is shared by every app of one vendor on a phone, migration 010). There is no raw-metadata copy: `event_metadata` was dropped in migration 009
- **Raw SQL queries** in `event_crud.py` use `CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id` pattern to handle NULL app_id filtering in PostgreSQL
- **A website's `visits` and `page_views`** (ADR-005) are made from its events by one SQL derivation (`visit_crud.merge`), in the ingest's transaction; the Web and Journey pages read them, never `events`. Every column must come out the same whatever order the events arrive in (`tests/test_visit_rows.py`). A new column needs a migration, then `python -m app.scripts.rebuild_visits`. A test that writes events straight to the table calls `tests/website_rows.py`
- **Journey page** requires app selection — cross-app Sankey flows are meaningless
- **A query that joins a website's rows** goes through `web_crud`'s `_read`, or calls `never_row_by_row` (`app/crud/_planning.py`) first: with statistics that do not know the website, any join but a hash takes minutes
- **What a website copies** is three files, unchanged and MIT: `scripts/website/luxanalytics.py` (its server's routes and tag; tested in `tests/test_site_sender.py`, which also runs the guide's sample site), `scripts/website/luxanalytics_head.html` and `app/static/js/beacon-consent.js` (tested in `tests/browser/journeys.py`). They run in other sites, so nothing of this app's is imported, and no site's host, path or product is named. luxarch judges `app/` alone, and a fleet site has the module there: after a change to it, run `luxarch --rule . --path app/core/luxanalytics.py` on a scratch copy of this repo that has it in `app/core/`
- **A website's pages take one `WebSelection`** (website, start, end, filters) from their address (`WebQuery`): a new filter is a field there, a dimension of `web_crud`'s `FILTERS` and a tag in `app/web/web_page_address.py`. A filter picks whole visits
- **Web page** requires a website, and lists them all under All Apps. A page route that renders the nav depends on `selected_app_kind` (or `cookie_app_kind`), or its nav shows every page; what the figures mean is in `docs/web-analytics.md`
- **Device queries** filter on `Device.last_seen` for time range
- **LoggingMiddleware** has early return for non-API routes to prevent body stream consumption on Python 3.14
- **Body limits**: nginx holds every body to 10 MB (`RequestSizeLimitMiddleware` is disabled); `FormBodyLimitMiddleware` refuses a web route's body past 64 KB before it is parsed, which is before the sign-in check; ingest refuses a request over 50,000 metadata entries (413) before validating it
- **An event's stored size is bounded** at ingest (`EventBase.fit_metadata`): values cut, then properties dropped past 64 KB; the numbers are the owner's ruling and documented in `docs/event-format.md`
- **Inside a session, events are ordered and measured by `timestamp`** (one `received_at` covers a whole batch); a page's time window is still `received_at`. Every newest-first list orders by `NEWEST_FIRST` (`event_crud.py`), a total order
- **`?app_id=` (empty) is All Apps**; with no `app_id` a page reads the nav cookie, which every tab shares
- **`EVENT_TIMESTAMP_FUTURE_TOLERANCE`** defaults to 60 seconds

## Production Infrastructure

- **Host**: the prod node behind an ssh jump host — `PROD_NODE` / `PROD_JUMP` in `Makefile.local` (an older `PROD_HOST=user@node` still works)
- **Path**: `/opt/luxardolabs/luxanalytics`
- **Registry**: builds go to the private fleet registry `$(REGISTRY)/luxardolabs/luxanalytics` (host in `Makefile.local`); releases are promoted to `ghcr.io/luxardolabs/luxanalytics`, and prod runs `${REGISTRY}/luxardolabs/luxanalytics:${TAG}` with `REGISTRY=ghcr.io` and `TAG` set in `deploy/prod/.env.prod`
- **Nginx**: the source of truth is `conf.d/analytics.luxardolabs.com.conf` in the `nginx-ovh` repo (its CLAUDE.md is the procedure); `deploy/prod/analytics.luxardolabs.com.conf` is a copy: change `nginx-ovh` first, then copy it here
- **Compose**: the ONE `compose.yml` (repo root) — `make prod-sync` / `prod-deploy` send it and `deploy/prod/.env.prod` (installed as the node's `.env`) and `PROD_FILES` (`scripts/backup.sh`), checksummed, and nothing else. The app's `env_file` is `${APP_ENV_FILE}` (`.env.dev` in dev, `.env` on the node, `test-suite.env` in the suite); environments differ only by their env file (template `.env.example`), `COMPOSE_PROFILES` starts the app (`prod`: `luxanalytics_app`, on the shared `luxardolabs` network the host's nginx uses; `dev`: `luxanalytics_app_dev` behind the dev-only nginx, on no shared network), compose never builds
- **Image**: one per release (`IMAGES := app`). The backup service is the stock `postgres:18-alpine` with `scripts/backup.sh` bind-mounted; the deploy sends the script (`PROD_FILES`)
- **Migrations**: the deploy runs `alembic upgrade head` once (`DEV_MIGRATE` / `PROD_MIGRATE`); the app's start never migrates (`repo.migrations_run_at_deploy`). The lifespan's first statement is the emitted db-wait (`app/db/db_wait.py`); readiness answers from its `database_ready`
- **Port mapping**: 4000:4000 (no mental remapping)
- **Backups**: the `backup` compose profile (on in `.env.prod`) runs `luxanalytics_backup` (`scripts/backup.sh`, bind-mounted): a daily gzip `pg_dump` into `backups/` on the node, 14 days kept (a dump goes only when more than 14 exist and it is 14 days old), unhealthy when the newest is over two days old; `make prod-backup` pulls one off-node. A purged day or an erased person stays in the daily dumps until they expire, and in a hand-made one until it is deleted

## Environment Variables

See `.env.example` for every variable; production values live in the owner's gitignored prod env file (the one `make prod-sync` ships). Key ones:

- `DATABASE_URL` — `postgresql+asyncpg://` (the fleet driver; the emitted test harness and `make db-verify` assume it)
- `DASHBOARD_PASSWORD` — change from default
- `HMAC_KEYS` — JSON string `{"app_id": "secret"}`
- `EXTERNAL_URL` — `https://analytics.luxardolabs.com`
