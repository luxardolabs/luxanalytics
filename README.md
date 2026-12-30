# LuxAnalytics

The analytics event collector for Luxardo Labs' iOS apps: a FastAPI API that ingests events from the Swift SDK, and a Tailwind + HTMX dashboard to explore them. PostgreSQL stores the events, Redis holds the rate-limit windows.

The client is the Swift SDK, [luxardolabs/luxanalytics-swift](https://github.com/luxardolabs/luxanalytics-swift) (MIT). This repository is the server, which you can self-host (see Self-hosting).

## Features

- **Ingest:** single or batched events (bulk insert, up to 1000 per request), zlib/deflate request compression, two authentication modes: HMAC-SHA256 signatures (a timestamp window bounds replays, a Redis mark on each stored request answers a repeat as a duplicate while Redis is configured, and an event `id` makes a replay harmless), and Sentry-style DSNs.
- **Event model:** each event keeps its device context in columns (`device_id`, `device_model`, `os_version`, `app_version`, `platform`, `device_type`, `build_number`, `screen_resolution`, `locale`, `timezone`, `is_testflight`); everything else is `properties` JSONB. A `devices` table is upserted on ingest with each app install's latest values (one row per app and device).
- **Retention and erasure:** events are kept for ever until you set `EVENT_RETENTION_DAYS` (30 or more; `.env.example` sets 397, 13 months) or an app's own number under Manage Apps (`0` keeps everything). Older events are then deleted daily, first about ten minutes after a start, once their day's totals (events, visitors, visits, busiest screens) are stored for good. The **Data** page shows what a number would delete before you set it, downloads the totals, and erases everything stored under one device, visitor or user id. See [ADR-001](docs/adrs/001-events-are-kept-for-a-set-time.md).
- **Dashboard:** overview, events, devices, errors, performance, features, journeys (Sankey and transition heatmap), feedback, a properties explorer with per-key deep dives, user profiles, sessions, and app management with DSNs. Session login; slider panels for detail views.
- **Operations:** rate limits per IP, and on ingest per client address, per device and per app in events (Redis, with an in-memory fallback), JSON logs on stdout, OpenTelemetry traces (a span per service method), a Prometheus scrape, and a health check that names the running build.

## Quick start (development)

Everything runs in containers through `make`; `make help` lists the targets.

```bash
cp .env.example .env.dev            # then set APP_ENV_FILE=.env.dev, DASHBOARD_PASSWORD, HMAC_KEYS, ...
cp Makefile.local.example Makefile.local   # registry host, prod node (gitignored)
make dev-deploy                     # build + push this commit, migrate (DEV_MIGRATE), pin it in .env.dev, start, smoke
make migrate                        # alembic upgrade head, in a throwaway container (the app never migrates itself)
```

The dev stack runs on the fleet's dev host (`DEV_HOST` in the Makefile, an ssh alias) and is reached at its dev name, `https://dev-analytics.luxardolabs.com` (`SMOKE_URL`), through that host's edge; the dashboard is `/dashboard/overview`. The app itself listens on port 4000 inside the stack's own network, `luxanalytics_front`, which the examples below call `localhost:4000`; on dev only the stack's nginx reaches it (`luxanalytics_app_dev` in `compose.yml`).

## Development

```bash
make test        # the full suite against a throwaway Postgres and Redis
make check       # THE gate: guard pins, lint, mypy, tests, luxarch, luxaudit, gitleaks
make db-verify   # migrate an empty database to head and diff it against the models
make migrate-create   # a new Alembic revision
make css-watch   # live Tailwind rebuilds while editing templates
make format      # the fleet formatter
```

Architecture, conventions and the full command list are in `CLAUDE.md`.

## Naming your apps

An **App ID** cannot be changed, and the ID of a deleted app cannot be used again, so agree on a pattern before the first one. We suggest the product's name for its mobile app, and the same with `-web` for its website:

| What                     | App ID          | Name         |
| ------------------------ | --------------- | ------------ |
| A mobile app             | `acme`          | Acme         |
| Its website              | `acme-web`      | Acme website |
| A second site for it     | `acme-docs-web` | Acme docs    |
| A website without an app | `blog-web`      | The blog     |

- **Always add `-web` to a website**, also when there is no app: one may come later, and it needs the plain name.
- **Use lowercase letters, digits and hyphens.** An app and its website then sort side by side.
- **Use the same ID on every LuxAnalytics server**, development and production. The DSN is what differs.
- **Leave out what can change:** a domain or `www`, an environment, a version, a team.

The **Name** is what people read in the dashboard, and it can change at any time. Nothing enforces this pattern, and IDs that do not follow it work the same.

## API Endpoints

Websites are counted too, by a small script each site serves from its own domain, set up with one DSN in the site's app: [docs/web-analytics.md](docs/web-analytics.md). What is collected, what never is, and what you can configure is recorded in the [architecture decisions](docs/adrs/README.md).

The full client contract (body shapes, field rules, idempotency, compression, response codes, the event names the dashboard reads) is [docs/event-format.md](docs/event-format.md). This section is a summary. The generated contract is [openapi.json](openapi.json), held to each version's baseline in `openapi/` by `make api-contract`.

The API has two versions over the same data. `/api/v1` is the one the iOS SDK uses. `/api/v2` serves the same routes with every answer as `{"data": …}` and every error as `{"error": "<CODE>", "message": "…", "errors": [], "request_id": …}`.

### Core Endpoints

- `GET /` - Redirects to the dashboard
- `GET /dashboard/overview` - Analytics dashboard (session login)
- `GET /api/v1/stats/overview` - Cross-app stats as JSON (dashboard session required)
- `GET /health` - Liveness: `status`, `version`, `build_commit`, `build_timestamp`; no I/O
- `GET /health/ready` - Readiness, the container healthcheck's route: 200 while the database answers `SELECT 1` within 1.5 s, else 503; the body reports the database (with pool counters) and Redis
- `GET /metrics` - Prometheus scrape (process, GC and `db_pool_*` series)

`/health` is public. `/health/ready` and `/metrics` are internal: the production nginx answers 404 for both, so scrape and probe them from inside the network.

### Event Collection API

#### Primary Endpoint with HMAC Authentication

```bash
# Example with HMAC signature (required for production)
TIMESTAMP=$(date +%s)
KEY_ID="your_app_id"
HMAC_SECRET="your_hmac_secret"
PAYLOAD='{"name": "screen_view", "timestamp": "2024-01-01T12:00:00", "user_id": "user123"}'

# Calculate HMAC signature
SIGNATURE=$(echo -n "${PAYLOAD}${TIMESTAMP}" | openssl dgst -sha256 -hmac "${HMAC_SECRET}" | cut -d' ' -f2)

curl -X POST "http://localhost:4000/api/v1/events/" \
  -H "Content-Type: application/json" \
  -H "X-HMAC-Signature: ${SIGNATURE}" \
  -H "X-Key-ID: ${KEY_ID}" \
  -H "X-Timestamp: ${TIMESTAMP}" \
  -d "${PAYLOAD}"
```

#### DSN-Style Endpoint (Sentry-compatible)

Each app registered in the dashboard (Apps) gets a DSN. `POST /api/v1/events/public` is the legacy DSN form, kept for older SDK builds.

```bash
# Using DSN format: https://PUBLIC_ID@host/api/v1/events/PROJECT_ID
DSN="https://abc123@analytics.example.com/api/v1/events/proj123"

# Extract components
PUBLIC_ID="abc123"
PROJECT_ID="proj123"

# Send event with Basic Auth
curl -X POST "http://localhost:4000/api/v1/events/${PROJECT_ID}" \
  -H "Content-Type: application/json" \
  -H "Authorization: Basic $(echo -n ${PUBLIC_ID}: | base64)" \
  -d '{"name": "test_event", "timestamp": "2024-01-01T12:00:00"}'
```

#### Compression Support

- `Content-Encoding: deflate` means the zlib format (RFC 1950) wrapping a DEFLATE stream, as RFC 9110 §8.4.1.2 defines it. The Swift SDK 1.1.0 and later sends exactly that.
- Raw DEFLATE (RFC 1951, no zlib wrapper) is still accepted, for apps on SDK 1.0.2 and earlier. New clients must not send it.
- Clients compress only above their threshold (the SDK's default is 1 KB).
- Where HMAC is used, the signature is over the compressed bytes.
- A body that is neither format gets `400 Invalid compressed data`.

#### Stats Endpoint

```bash
# Stats endpoint also requires HMAC authentication
curl -X GET "http://localhost:4000/api/v1/events/stats" \
  -H "X-HMAC-Signature: ${SIGNATURE}" \
  -H "X-Key-ID: ${KEY_ID}" \
  -H "X-Timestamp: ${TIMESTAMP}"
```

The answer is the app's `app_id`, its `total_events` and a constant `"status": "active"`. `/api/v2/events/stats` adds `is_active`, which is `false` for an app marked Inactive (its events are refused with a 403); read that field, not `status`, for the app's state.

### Event Formats

#### Single Event

```json
{
  "id": "5f0c3c1e-2c1b-4d8a-9a57-1d3c7f3e9b10",
  "name": "page_view",
  "timestamp": "2024-01-01T12:00:00",
  "user_id": "user123",
  "session_id": "session456",
  "metadata": {"page": "/home", "referrer": "google"}
}
```

#### Batch Events (Optimized for bulk insert)

```json
{
  "events": [
    {
      "name": "page_view",
      "timestamp": "2024-01-01T12:00:00",
      "user_id": "user123",
      "metadata": {"page": "/home"}
    },
    {
      "name": "button_click",
      "timestamp": "2024-01-01T12:01:00",
      "user_id": "user123",
      "metadata": {"button": "signup"}
    }
  ]
}
```

`id` is optional: a client-generated id (up to 64 characters), set once per event and resent unchanged on every retry. A resent event is acknowledged (2xx, counted in the response's `duplicates`) and not stored twice. A payload may be one event object, `{"events": [...]}` or a bare list. A batch is at most 1000 events and is bulk-inserted. A malformed payload is a 400, an invalid event a 422.

## Configuration

Environment variables, one file per environment (`.env.dev`, `deploy/prod/.env.prod`; the template is `.env.example`). The main ones:

| Variable                                                                                                               | Purpose                                                                                                                                                                                                                                                                   |
| ---------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DATABASE_URL`                                                                                                         | `postgresql+asyncpg://…`; keep `DB_POOL_PRE_PING=true` (it catches stale pooled connections)                                                                                                                                                                              |
| `DB_POOL_SIZE`, `DB_POOL_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE`                                           | Connection pool                                                                                                                                                                                                                                                           |
| `REDIS_URL`                                                                                                            | Rate limits (in-memory fallback when down; `/health/ready` reports redis `unhealthy`); connect timeout 1 s and reply timeout 2 s (1 s and 1 s for the login limit's synchronous client) unless the URL sets `socket_connect_timeout` / `socket_timeout`                   |
| `HMAC_KEYS`                                                                                                            | JSON `{"app_id": "secret"}` for signed ingest                                                                                                                                                                                                                             |
| `RATE_LIMIT_REQUESTS`, `STATIC_RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW`, `LOGIN_RATE_LIMIT`                           | Request limits                                                                                                                                                                                                                                                            |
| `IP_RATE_LIMIT_EVENTS`, `DEVICE_RATE_LIMIT_EVENTS`, `APP_RATE_LIMIT_EVENTS`, `INGEST_RATE_LIMIT_WINDOW`                | Ingest limits in events, per client address and per device (each at least 1000, the batch cap) and per app (above the address limit)                                                                                                                                      |
| `TRUSTED_PROXIES`                                                                                                      | Proxies whose `X-Forwarded-For` is believed: loopback and each proxy's own address, never a range (default `127.0.0.1,::1`; production needs at least one proxy address beyond loopback)                                                                                  |
| `ALLOWED_HOSTS`, `CORS_ORIGINS`, `EXTERNAL_URL`                                                                        | `ALLOWED_HOSTS` is required (comma list, no ports); CORS origins; the public base URL used in DSNs                                                                                                                                                                        |
| `EVENT_TIMESTAMP_FUTURE_TOLERANCE`                                                                                     | Seconds an event may be in the future (default 60)                                                                                                                                                                                                                        |
| `MAX_REQUEST_SIZE`                                                                                                     | Request body limit of the API (default 10 MB); a dashboard form is held to 64 KB                                                                                                                                                                                          |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`, `DASHBOARD_SESSION_SECRET`, `DASHBOARD_SESSION_TIMEOUT`                    | Dashboard login; the password is required                                                                                                                                                                                                                                 |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME` | The OTLP/HTTP collector's base URL (`http://collector:4318`) turns tracing on; name default `luxanalytics`. No credentials anywhere in the URL, its path included (the exporter logs the path when the collector is unreachable): they go in `OTEL_EXPORTER_OTLP_HEADERS` |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS`                                                                                    | Collector headers for traces only, sent instead of `OTEL_EXPORTER_OTLP_HEADERS`; pairs the OTel SDK cannot read refuse startup                                                                                                                                            |
| `LOG_LEVEL`                                                                                                            | Log level (JSON lines; caller fields under `attributes`)                                                                                                                                                                                                                  |

## Self-hosting

Each release is published as a public image, `ghcr.io/luxardolabs/luxanalytics:<version>` (from 2026.10.0), and runs from this repository's `compose.yml`. The daily backup service runs `scripts/backup.sh` from the same checkout in the stock `postgres:18-alpine` image. You need Docker with the compose plugin and a TLS reverse proxy.

```bash
# An install that ran 2026.12.3 or earlier does "Moving to Postgres 18" (below) first: this block
# alone would start it on an empty database.
cp .env.example .env.prod          # a new install: fill it in (below)
docker network create luxardolabs  # the app joins this network; your proxy should too
docker volume create luxanalytics-postgres18-data
docker compose --env-file .env.prod stop luxanalytics_app   # an upgrade: the migration takes the app's fixed address
docker compose --env-file .env.prod run --rm luxanalytics_app alembic upgrade head   # every install and upgrade
docker compose --env-file .env.prod up -d
```

The values that matter in `.env.prod`:

- `REGISTRY=ghcr.io` and `TAG=<a released version>`; never `latest`.
- `APP_ENV_FILE=.env.prod` (the app's env file, by the name compose finds it), `POSTGRES18_VOLUME=luxanalytics-postgres18-data`, `REDIS_VOLUME=luxanalytics-redis-data`; `COMPOSE_PROFILES=prod` starts the app, and without it `up -d` starts only the database and Redis (releases up to 2026.12.4 did not read it: set it before upgrading); `COMPOSE_PROFILES=prod,backup` adds the daily database dump into `./backups`.
- `POSTGRES_PASSWORD`, and `DATABASE_URL=postgresql+asyncpg://luxanalytics:<that password, percent-encoded>@172.28.44.12:5432/luxanalytics` (the database's fixed address in `compose.yml`; a name could be claimed by another container on the shared network). Encode `@` as `%40` and a literal `%` as `%25` (also `:`, `/`, `?` and `#`); a raw `%40` is read as `@`, which differs from `POSTGRES_PASSWORD`.
- `ENVIRONMENT=production`, `DASHBOARD_PASSWORD` (12+ characters, not a default), `DASHBOARD_SESSION_SECRET` (required, 32+ characters), `EXTERNAL_URL=https://<your host>`. `TRUSTED_PROXIES` (required): `127.0.0.1,::1` and your proxy's own IP address on the `luxardolabs` network. You provide that address and keep it fixed (for example a subnet you pin for the network and an `ipv4_address` for the proxy); never a range or the network's gateway. Production refuses to start unless at least one address beyond loopback is named. Startup refuses an unsafe production configuration and says which setting is wrong.
- Leave the commented keys commented unless you change one: a blank value overrides the default.

The app never migrates its database itself: run the `alembic upgrade head` line above before starting each new version (it is the deploy's step, as `make prod-deploy` does for production). On start the app waits up to 120 s for the database to answer, then exits (code 3) so its restart policy tries again. The app listens on port 4000 inside the `luxardolabs` network (`luxanalytics_app:4000`) and publishes no port: put your proxy on that network and forward `Host` and `X-Forwarded-For`. The app also joins `luxanalytics_front`, a network compose creates with the fixed subnet `172.28.44.0/24` (the proxy, the app, the database and Redis at fixed addresses): if `docker compose up` reports overlapping IPv4 subnets, a network on your host already holds that range (`docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}}{{end}}'` names it). Keep `/health/ready` and `/metrics` off the public internet (`/health` names only the running version and may be public); `deploy/prod/analytics.luxardolabs.com.conf` is a working nginx example. Then sign in at `/dashboard/overview`, register an app under Apps, and give its DSN to the SDK ([docs/event-format.md](docs/event-format.md) is the wire format).

## Moving to Postgres 18

The stack runs Postgres 18. An 18 server cannot read the files of a 16 one, so an install that ran an earlier release (Postgres 16) copies its data into a new volume once. Until `POSTGRES18_VOLUME` is set, compose refuses to start, and nothing is touched. The old volume is only read, and is the way back.

Run it on the machine that runs the stack, in the deploy directory, with the earlier release still in place. `ENV=.env.prod` is the self-hosting name (`.env` on Luxardo Labs' node; there, first run `cp -p deploy/prod/.env.prod deploy/prod/.env.prod.pg16` in the checkout that deploys).

```bash
ENV=.env.prod
pg18() { docker run --rm -i --network container:luxanalytics_db -v "$PWD/pg18-upgrade:/dump" -e PGHOST=127.0.0.1 -e PGUSER=luxanalytics -e PGDATABASE=luxanalytics postgres:18-alpine "$@"; }
counts() { printf '%s\n' "select format('select %L, count(*) from %I', tablename, tablename) from pg_tables where schemaname = 'public' order by tablename \gexec" | pg18 psql -XAt -v ON_ERROR_STOP=1; }

mkdir -m 0700 pg18-upgrade         # it will hold every event
cp -p "$ENV" "$ENV.pg16"; cp -p compose.yml compose.yml.pg16   # the way back needs both
docker compose --env-file "$ENV" --profile backup stop luxanalytics_app luxanalytics_backup
counts > pg18-upgrade/before.txt
pg18 pg_dump -Fc -f /dump/luxanalytics.dump
docker compose --env-file "$ENV" stop luxanalytics_db
docker volume create luxanalytics-postgres18-data
```

Now put the new release in place: its `compose.yml`, and in the env file its `TAG`, `POSTGRES18_VOLUME=luxanalytics-postgres18-data` (this release does not read `POSTGRES_VOLUME`), `COMPOSE_PROFILES=prod` (`prod,backup` with the daily dump), `@172.28.44.12:5432` as the host in `DATABASE_URL`, and `REDIS_URL=redis://172.28.44.13:6379/0` unless you run a Redis of your own. Then:

```bash
docker compose --env-file "$ENV" up -d --wait luxanalytics_db
pg18 pg_restore --exit-on-error -d luxanalytics /dump/luxanalytics.dump
pg18 vacuumdb --analyze-in-stages --quiet
counts | diff pg18-upgrade/before.txt - && echo MATCHES
docker compose --env-file "$ENV" run --rm luxanalytics_app alembic upgrade head
docker compose --env-file "$ENV" up -d
```

Go on past the `diff` only when it prints `MATCHES`. To go back at any step, put `compose.yml.pg16` and `$ENV.pg16` back under their own names and run `docker compose --env-file "$ENV" up -d`: the old volume is as it was, without anything written since, and a dump made on 18 does not restore into 16. Before trying again, remove `pg18-upgrade` and the new volume. Remove `pg18-upgrade` once the new stack is verified, and the old volume when you no longer need the way back.

## Production

Luxardo Labs' own deployment. Production runs the released image (`make release` cuts `:VERSION`; `make release-public` publishes it to `ghcr.io/luxardolabs/`) from the one `compose.yml` with `deploy/prod/.env.prod`, behind nginx (`deploy/prod/analytics.luxardolabs.com.conf`). `make prod-deploy` is the fleet's prod-deploy block: it pins `TAG`, sends `compose.yml`, `scripts/backup.sh` (`PROD_FILES`) and the env file (as the node's `.env`), pulls, runs `alembic upgrade head` once in a throwaway container of the release, recreates the stack, waits for it to be healthy and checks that `https://analytics.luxardolabs.com/health` names the version. On the node the env file is `.env`, so `deploy/prod/.env.prod` sets `APP_ENV_FILE=.env` (not `.env.prod`, the self-hosting name above: a node may still hold a stale `.env.prod` from before the block).

```bash
make release && make release-public && make prod-deploy   # or: make prod-release
make prod-health / prod-ps / prod-logs / prod-version
```

nginx looks the app's address up again every 10 seconds, so the deploy's live check can meet a 502 in the first seconds after the app restarts. If `make prod-deploy` ends with `DEPLOY NOT LIVE … 502` while every container is healthy, run `make prod-health` again after 10 seconds. The nginx config's source of truth is `conf.d/analytics.luxardolabs.com.conf` in the `nginx-ovh` repository; the file in `deploy/prod/` is a copy, so change `nginx-ovh` first.

**Rolling back.** To a release that runs Postgres 18 and knows the database's revision: `git checkout v<older>`, then `make prod-deploy VERSION=<older> PROD_MIGRATE=`.

To one that does not know the database's revision, first run `make prod-migrate-down REV=<the last revision it knows>` from the running release. It stops the app, writes a dump to `backups/luxanalytics-before-downgrade-<time>.sql.gz`, and goes down one revision at a time, each committed by itself. What a revision added is lost when it is undone, and going up again brings it back empty: below `015_retention`, `daily_totals` (the only record of the days already deleted) and every app's own retention; below `014_app_kind_and_hosts`, which apps are websites and their hosts. An app set to keep everything would then follow `EVENT_RETENTION_DAYS`, and the first daily pass would delete its older events. So the way back up, after a downgrade that stopped partway or a rollback you undo, is to restore the dump into an empty database (below), not `alembic upgrade head` alone. If it stops partway and you still want to go down, fix what it reports and run it again. Delete the dump when you no longer need it: it holds events the retention would have deleted.

Every release up to 2026.12.3 runs Postgres 16, so the way back to it is the volume the move left untouched. **What was written since the move is lost,** and a dump made on Postgres 18 does not restore into 16. Copy `deploy/prod/.env.prod.pg16` back over `deploy/prod/.env.prod`, then `git checkout v2026.12.3` and `make prod-deploy VERSION=2026.12.3 PROD_MIGRATE=`. For a release before that one, go on from there with the 2026.12.3 README, "Rolling back".

The `backup` compose profile (on in prod) runs `scripts/backup.sh` (bind-mounted into `postgres:18-alpine`): a daily gzip `pg_dump` into `backups/` on the node, keeping 14 days of them (a burst of restarts never pushes out the daily history), and the service turns unhealthy when the newest dump is over two days old. `make prod-backup` pulls a copy off-node; run it immediately before any deploy that migrates. A dump holds the events and people deleted since it was taken, and the DSN a website had then (one replaced since because it leaked is replaced again after a restore): a purged day stays in the daily dumps for up to 14 more days, and in a dump `make prod-backup` or `make backup` made until you delete that file yourself. A restore brings back the people erased since the dump, so erase them again, and each app's retention as it was then: if one was set to keep everything since, comment out `EVENT_RETENTION_DAYS` before restoring (in prod, in `deploy/prod/.env.prod`, then `make prod-sync`: the restore starts the app on the node's own copy), set the app's number again, then put `EVENT_RETENTION_DAYS` back and deploy. The daily pass deletes past days again by itself. Dumps leave out the dashboard's session generation, so a restored database signs every session out (the app writes a fresh generation when it starts). Restore with `make prod-restore FILE=backups/<dump>.sql.gz` (prod) or `make restore FILE=…` (dev). It refuses a dump pg_dump did not finish (no closing line; a whole gzip) and a database that is not empty. It then stops the app and restores in one transaction, dropping any session generation an older dump still carries, and reports what it knows. A stream that never reaches the restore's COMMIT keeps nothing. A dump that ends the transaction itself (a stray COMMIT edited in) is caught as it runs and reported as not finished, though it may have left part of itself. Last, it runs `alembic upgrade head` in a throwaway container of the app's image, so a dump from an older release is brought to the current schema, and then starts the app. The database must be empty first: the restore refuses to mix a dump into an existing schema. In dev, `make down`, then `docker volume rm` and `docker volume create` the `POSTGRES18_VOLUME` from `.env.dev` (it is external, so compose never creates it), then `docker compose --env-file .env.dev up -d luxanalytics_db`. In prod, on the node in the deploy directory, stop what connects to the database but leave the database running, with `docker compose -f compose.yml stop luxanalytics_app luxanalytics_backup` (not `make prod-stop`, whose `down` removes `luxanalytics_db` as well). Then run `docker exec luxanalytics_db psql -U luxanalytics -d postgres -c 'DROP DATABASE luxanalytics WITH (FORCE)' -c 'CREATE DATABASE luxanalytics'`. `make prod-restore` starts the app afterwards; bring the backup service back on the node with `docker compose -f compose.yml up -d luxanalytics_backup`. A dump holding large objects is refused up front: pg_dump commits them in a transaction of their own, and the app keeps none. Rolling back below migration 011 (the session generation) also needs `redis-cli DEL dashboard:sessions_valid_after`: the earlier release reads that key, which logouts since 011 never wrote, and a missing key signs everyone out.

## Troubleshooting

- **"Invalid compressed data":** send `Content-Encoding: deflate` and sign the compressed body.
- **HMAC failures:** the timestamp must be within the tolerance window; the signature is over `payload + timestamp`; the key id must be in `HMAC_KEYS`; a 403 is a wrong signature or an app marked Inactive (Inactive stops both HMAC and DSN ingest).
- **"password authentication failed" from the pool:** usually a stale pooled connection, not a password. Keep `DB_POOL_PRE_PING=true` and set `DB_POOL_RECYCLE` below the network idle timeout.
- **400 on every request after a deploy:** the proxy must forward `Host $host`; the app only answers hosts in `ALLOWED_HOSTS`, which is required (no default; the app does not start without it).

## License

The server is licensed under the GNU Affero General Public License v3.0 (`LICENSE`).
