"""A restore migrates before the app starts.

The start never migrates (repo.migrations_run_at_deploy), and a dump from before migration 011 has no
dashboard_session_state table, which the start writes: an app started on it crash-loops, and a
migration `exec`'d into that container never runs. So `make restore` and `make prod-restore` migrate
in a throwaway container of the app's image first, then start the app.

Also here: a signed stats read for a deleted app is refused under the soft-delete hook (the HMAC
path reads the app with include_deleted), beside a live app's control.
"""

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import Connection, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import app.db.database as database_module
import app.main as main_module
from alembic import command
from app.core.config import settings
from app.models.app_model import App
from tests.test_app_rate_limit import _signed
from tests.test_apps_web import _login

MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"
SCHEMA = "restore_migrates_first"
DEV, PROD = "luxanalytics_app_dev", "luxanalytics_app"


def _migrate_with(service: str) -> str:
    return f"run --rm --no-deps -T {service} alembic upgrade head"


def _start_with(service: str) -> str:
    return f"up -d {service}'" if service == PROD else f"up -d {service}\n"


def _recipe(target: str) -> str:
    """The recipe lines of one Makefile target, up to the next target."""
    text_ = MAKEFILE.read_text()
    found = re.search(
        rf"^{re.escape(target)}:.*\n((?:\t.*\n|#.*\n|\s*\n)*)", text_, re.M
    )
    assert found, f"no {target} target in the Makefile"
    return found.group(1)


@pytest.mark.parametrize(
    ("target", "service"), [("restore", DEV), ("prod-restore", PROD)]
)
def test_a_restore_migrates_before_it_starts_the_app(target: str, service: str) -> None:
    recipe = _recipe(target)
    migrate, start = _migrate_with(service), _start_with(service)

    assert migrate in recipe, f"{target} does not migrate in a throwaway container"
    assert start in recipe
    assert recipe.index(migrate) < recipe.index(start), (
        f"{target} starts the app before migrating the restored dump"
    )
    assert f"exec -T {service} alembic" not in recipe


def test_make_migrate_stops_the_app_before_its_throwaway_migration() -> None:
    """The throwaway container takes the app service's fixed address on
    luxanalytics_front, which a running app holds ("Address already in use"); a stopped one frees
    it. So `make migrate` stops the app, migrates, then starts it."""
    recipe = _recipe("migrate")
    stop, migrate, start = f"stop {DEV}", _migrate_with(DEV), _start_with(DEV)

    assert stop in recipe and migrate in recipe and start in recipe
    assert recipe.index(stop) < recipe.index(migrate) < recipe.index(start)


def test_the_repos_prod_targets_log_in_as_prod_user() -> None:
    """The repo's prod targets
    log in as PROD_USER on PROD_NODE, as the prod-deploy block does."""
    text_ = MAKEFILE.read_text()
    for name in ("NODE_SSH", "NODE_SSH_TTY"):
        line = re.search(rf"^{name} = (.*)$", text_, re.M)
        assert line, f"no {name} in the Makefile"
        assert "$(PROD_USER)@$(PROD_NODE)" in line.group(1), line.group(1)


@pytest_asyncio.fixture
async def restored(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """A database restored from a dump: a schema of its own, at the revision the test migrates it
    to."""
    engine = create_async_engine(
        settings.DATABASE_URL,
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await engine.dispose()


async def _migrate(engine: AsyncEngine, revision: str) -> None:
    cfg = Config("alembic.ini")

    def _upgrade(connection: Connection) -> None:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, revision)

    async with engine.begin() as conn:
        await conn.run_sync(_upgrade)


async def _start_app_on(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's real lifespan startup (and shutdown) against `engine`."""
    monkeypatch.setattr(main_module, "async_engine", engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    for module in (main_module, database_module):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)

    async def _noop() -> None:
        return None

    monkeypatch.setattr(main_module, "close_redis_client", _noop)
    monkeypatch.setattr(main_module, "shutdown_tracing", lambda **_: None)
    async with main_module.lifespan(main_module.app):
        pass


@pytest.mark.db
async def test_the_start_refuses_a_pre_011_dump_that_was_not_migrated(
    restored: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the restore migrates first: the start alone cannot serve a pre-011 dump."""
    await _migrate(restored, "010_devices_per_app")

    with pytest.raises(ProgrammingError, match="dashboard_session_state"):
        await _start_app_on(restored, monkeypatch)


@pytest.mark.db
async def test_a_pre_011_dump_migrated_to_head_lets_the_app_start(
    restored: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _migrate(restored, "010_devices_per_app")
    await _migrate(restored, "head")  # the restore's throwaway-container step

    await _start_app_on(restored, monkeypatch)


@pytest.mark.db
async def test_a_live_apps_signed_stats_read_is_served(
    client: AsyncClient, sample_app: App
) -> None:
    response = await client.get(
        "/api/v1/events/stats", headers=_signed(b"", sample_app.app_id)
    )
    assert response.status_code == 200, response.text


@pytest.mark.db
async def test_a_deleted_apps_signed_stats_read_is_refused(
    client: AsyncClient, sample_app: App
) -> None:
    await _login(client, "198.51.100.179")
    assert (await client.delete(f"/apps/{sample_app.app_id}")).status_code == 200

    response = await client.get(
        "/api/v1/events/stats", headers=_signed(b"", sample_app.app_id)
    )
    assert response.status_code == 403, response.text
