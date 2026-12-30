# LUXANALYTI-227

- Before the deploy, set `COMPOSE_PROFILES=prod,backup` in `deploy/prod/.env.prod` (it says `backup`): the app starts under the `prod` profile. Self-hosted installs set `COMPOSE_PROFILES=prod`, or `prod,backup` with the daily dump, before they upgrade; without it `up -d` starts no app.
- The deploy recreates the database and Redis once, because they leave the shared `luxardolabs` network: expect some seconds without service.
