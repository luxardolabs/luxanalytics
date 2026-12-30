"""Rolling back below migration 013.

Every release up to 2026.11.1 runs `alembic upgrade head` itself at start and exits when it fails.
Its script directory is this one without 013 and what follows it, so on a database at head it cannot
locate the revision and crash-loops. `make prod-deploy VERSION=<older> PROD_MIGRATE=` therefore cannot bring it
back. The rollback the 2026.12.3 README documents first downgrades with this release (`make prod-migrate-down
REV=012_drop_chain_only_defaults`), and then the older release starts.

The older release's scripts are rebuilt as this checkout's alembic/ without 013 and later, the
directory v2026.11.1 ships.
"""

import re
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from alembic import command
from app.core.config import settings

SCHEMA = "rollback_below_013"
REPO = Path(__file__).resolve().parents[1]
BELOW_013 = "012_drop_chain_only_defaults"


@pytest_asyncio.fixture
async def at_head(real_commits: None) -> AsyncIterator[AsyncEngine]:
    """A database this release's deploy brought to head."""
    engine = create_async_engine(
        settings.DATABASE_URL,
        connect_args={"server_settings": {"search_path": SCHEMA}},
    )
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
    try:
        await _alembic(engine, str(REPO / "alembic"), "upgrade", "head")
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await engine.dispose()


async def _alembic(
    engine: AsyncEngine, script_location: str, verb: str, revision: str
) -> None:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", script_location)

    def _run(connection: Connection) -> None:
        cfg.attributes["connection"] = connection
        getattr(command, verb)(cfg, revision)

    async with engine.begin() as conn:
        await conn.run_sync(_run)


def _older_release_scripts(tmp_path: Path) -> str:
    old = tmp_path / "alembic"
    shutil.copytree(REPO / "alembic", old)
    for f in (old / "versions").glob("[0-9]*.py"):
        if f.name >= "013":
            f.unlink()
    return str(old)


@pytest.mark.db
async def test_the_older_release_cannot_start_on_013(
    at_head: AsyncEngine, tmp_path: Path
) -> None:
    """Why a plain `prod-deploy VERSION=<older> PROD_MIGRATE=` is no rollback below 013."""
    with pytest.raises(CommandError, match="Can't locate revision"):
        await _alembic(at_head, _older_release_scripts(tmp_path), "upgrade", "head")


@pytest.mark.db
async def test_downgrading_with_this_release_lets_the_older_release_start(
    at_head: AsyncEngine, tmp_path: Path
) -> None:
    # make prod-migrate-down REV=012_drop_chain_only_defaults: this release's scripts, which know every revision
    await _alembic(at_head, str(REPO / "alembic"), "downgrade", BELOW_013)
    # the older release's start-time `alembic upgrade head`: nothing to do, and it starts
    await _alembic(at_head, _older_release_scripts(tmp_path), "upgrade", "head")


def test_prod_migrate_down_stops_the_app_before_a_throwaway_downgrade() -> None:
    makefile = (REPO / "Makefile").read_text()
    found = re.search(r"^prod-migrate-down:.*\n((?:\t.*\n)*)", makefile, re.M)
    assert found, "no prod-migrate-down target"
    recipe = found.group(1)
    stop = "stop luxanalytics_app'"
    dump = "$(MAKE) prod-backup BACKUP_FILE=backups/luxanalytics-before-downgrade-"
    down = "run --rm --no-deps -T luxanalytics_app alembic downgrade $(REV)"
    assert 'test -n "$(REV)"' in recipe
    assert stop in recipe and dump in recipe and down in recipe
    # Each revision commits by itself, and 015's downgrade drops the only record of deleted days.
    assert recipe.index(stop) < recipe.index(dump) < recipe.index(down)
