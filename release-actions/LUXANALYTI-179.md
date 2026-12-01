- **Before the first deploy on the prod-deploy block** (owner checkout):

  1. `deploy/prod/.env.prod` gains `APP_ENV_FILE=.env` and keeps `DEPLOY_ENV=prod`. This release no longer reads `DEPLOY_ENV`, but a rollback to 2026.11.1 deploys that release's compose.yml, which does. compose.yml's app reads `env_file: ${APP_ENV_FILE}`, and the block installs this file on the node as `.env`. `.env.dev` gains `APP_ENV_FILE=.env.dev`.
  1. `make prod-nginx` pushes the nginx config that serves `GET /health` publicly (`/health/ready` and `/metrics` stay internal). `make prod-deploy` reads the live version from https://analytics.luxardolabs.com/health and fails without it.
  1. After `make release-public`, make the new GHCR package `ghcr.io/luxardolabs/luxanalytics-backup` public, as `luxanalytics` is. The node pulls it anonymously for the backup service.
  1. Optional: Makefile.local's `PROD_HOST=user@node` may become `PROD_NODE=node`, with the login in `PROD_USER` (root by default). The Makefile reads either.

- **The deploy migrates, the start never does.** `make prod-deploy` runs `alembic upgrade head` once, in a throwaway container of the release, before the stack is recreated. This release ships migration 013: apps' keys become unique over live rows, and the deleted_at index is dropped. There is no `make prod-migrate` any more. A rollback to 2026.11.1 has three steps (README, Production, "Rolling back"):

  1. `make prod-backup`.
  1. `make prod-migrate-down REV=012_drop_chain_only_defaults`, which downgrades 013 with this release's image.
  1. Deploy 2026.11.1 from a `v2026.11.1` checkout with its own `make prod-deploy PROD_TAG=2026.11.1`.

  `make prod-deploy VERSION=<older> PROD_MIGRATE=` alone does not work here: 2026.11.1 migrates itself at start and does not know 013, and its tag has no backup image.

- **Heads-up for self-hosters:** the app no longer migrates at start. On every upgrade:

  1. `docker compose --env-file .env.prod stop luxanalytics_app`. The migration container takes the app's fixed address, which a running app holds.
  1. `docker compose --env-file .env.prod run --rm luxanalytics_app alembic upgrade head`.
  1. `docker compose --env-file .env.prod up -d`.

- **Also for self-hosters:** set `APP_ENV_FILE=.env.prod` in place of `DEPLOY_ENV`. The backup service now runs `ghcr.io/luxardolabs/luxanalytics-backup:<version>`, and `scripts/init.sql` is gone: the extensions it made were unused.

- **The node keeps stale files** from the old prod-sync: `.env.prod`, `scripts/init.sql` and `scripts/backup.sh` beside compose.yml. Nothing reads them after this deploy. Removing them from the node is the owner's call.
