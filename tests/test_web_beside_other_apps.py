"""A website's events and settings beside the other apps': another app's users, repeated deliveries,
the documented proxy, and migration 014 on a database in use."""

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from tests.website_rows import many_connections

pytestmark = pytest.mark.db

PROJECT = "7000000000000001"
REPO = Path(__file__).resolve().parents[1]
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": CHROME, "Origin": "https://www.example.com"}


@pytest_asyncio.fixture
async def site(db: AsyncSession) -> App:
    app = App(
        id=uuid4(),
        public_id="website_public_id_123456789",
        project_id=PROJECT,
        app_id="www",
        name="Website",
        kind=AppKind.WEB,
        allowed_hosts=["www.example.com"],
    )
    db.add(app)
    await db.flush()
    return app


def _batch(**top: Any) -> dict[str, Any]:
    return {
        "visitor_id": "a" * 32,
        "session_id": "b" * 32,
        "events": [
            {
                "id": uuid4().hex,
                "type": "view",
                "view_id": "c" * 32,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "path": "/about",
            }
        ],
        **top,
    }


# ── an anonymous caller names someone else's user ──


@pytest.mark.parametrize("claimed", [None, "alice"], ids=["control", "claimed"])
async def test_an_anonymous_visitor_does_not_enter_a_mobile_users_profile(
    dashboard_client: AsyncClient,
    db: AsyncSession,
    site: App,
    sample_app: App,
    claimed: str | None,
) -> None:
    db.add(
        Event(
            id=uuid4(),
            app_id=sample_app.app_id,
            name="screen_viewed",
            timestamp=datetime.now(UTC),
            user_id="alice",
            session_id="phone-session",
            device_id="alice-phone",
            platform="ios",
            properties={"screen": "home"},
        )
    )
    await db.flush()
    body = _batch(**({"user_id": claimed} if claimed else {}))
    body["events"][0]["path"] = "/forged-page"
    answer = await dashboard_client.post(
        f"/api/v2/web/{PROJECT}/events", json=body, headers=HEADERS
    )
    assert answer.status_code == 204
    from app.main import app as application

    url = str(
        application.url_path_for("dashboard.users.profile_panel", user_id="alice")
    )
    panel = (await dashboard_client.get(url + "?app_id=")).text
    assert "phone-session"[:8] in panel, "control: the phone's own session is shown"
    assert "b" * 8 not in panel, (
        "a session no signed-in person had is on alice's profile"
    )


# ── a mobile app that was given a website's hosts ──


@pytest.mark.parametrize("kind", ["web", "mobile"])
async def test_hosts_typed_for_the_default_type_do_not_make_a_mobile_app(
    dashboard_client: AsyncClient, db: AsyncSession, kind: str
) -> None:
    """`Mobile app` is preselected, and the type cannot be changed later."""
    answer = await dashboard_client.post(
        "/apps/",
        data={
            "name": "Site",
            "app_id": "site",
            "kind": kind,
            "allowed_hosts": "www.example.com",
        },
    )
    app = (
        await db.execute(select(App).where(App.app_id == "site"))
    ).scalar_one_or_none()
    assert answer.status_code == 400 or (app and app.kind is AppKind.WEB), (
        answer.status_code,
        app and (app.kind, app.allowed_hosts),
    )


# ── what the documented proxy hands the site's visitors ──


@pytest.mark.parametrize("header", ["Set-Cookie", "Strict-Transport-Security"])
async def test_the_documented_proxy_keeps_the_apps_own_policy_off_the_site(
    client: AsyncClient, header: str
) -> None:
    """`Set-Cookie` is the control. The app's HSTS says includeSubDomains for two years, and the
    beacon is served from the site's own name."""
    script = await client.get("/static/js/beacon.js")
    assert script.status_code == 200
    guide = (REPO / "docs" / "web-analytics.md").read_text()
    hidden = guide.count(f"proxy_hide_header {header};") == 2
    assert hidden or header not in script.headers, script.headers.get(header)


# ── one event delivered many times at once ──


async def test_the_same_batches_at_once_are_stored_once(real_commits: None) -> None:
    from sqlalchemy import func

    from app.db.database import AsyncSessionLocal
    from app.models.device_model import Device
    from app.schemas.web_event_schema import WebEventBatch
    from app.services.core.web_ingest_core_service import WebIngestCoreService

    bodies = []
    for _ in range(4):
        body = _batch()
        body["events"] = [{**body["events"][0], "id": uuid4().hex} for _ in range(5)]
        bodies.append(body)

    async def deliver(body: dict[str, Any], turn: int) -> int:
        events = body["events"] if turn % 2 else body["events"][::-1]
        async with AsyncSessionLocal() as session:
            stored = await WebIngestCoreService(session).ingest(
                "www",
                WebEventBatch.model_validate({**body, "events": events}),
                "www.example.com",
                CHROME,
                f"198.51.100.{turn}",
            )
            await session.commit()
            return stored

    async with many_connections():
        stored = await asyncio.gather(
            *(deliver(body, turn) for turn in range(10) for body in bodies)
        )
        async with AsyncSessionLocal() as session:
            events = await session.scalar(select(func.count()).select_from(Event))
            devices = await session.scalar(select(func.count()).select_from(Device))
        assert (sum(stored), events, devices) == (20, 20, 1)


# ── migration 014 on a database in use ──


async def test_migration_014_up_down_up_keeps_every_app(real_commits: None) -> None:
    from alembic.config import Config
    from sqlalchemy import Connection, text
    from sqlalchemy.ext.asyncio import create_async_engine

    from alembic import command

    schema = "adversarial_014"
    engine = create_async_engine(
        settings.DATABASE_URL,
        connect_args={"server_settings": {"search_path": schema}},
    )

    async def run(verb: str, revision: str) -> None:
        cfg = Config(str(REPO / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO / "alembic"))

        def go(connection: Connection) -> None:
            cfg.attributes["connection"] = connection
            getattr(command, verb)(cfg, revision)

        async with engine.begin() as conn:
            await conn.run_sync(go)

    async def rows(columns: str) -> list[tuple[Any, ...]]:
        async with engine.begin() as conn:
            found = await conn.execute(
                text(f"SELECT {columns} FROM apps ORDER BY app_id")
            )
            return [tuple(r) for r in found]

    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        await run("upgrade", "013_apps_live_unique_keys")
        async with engine.begin() as conn:
            for n in range(50):
                await conn.execute(
                    text(
                        "INSERT INTO apps (id, public_id, project_id, app_id, name, "
                        "is_active, app_metadata, created_at, updated_at) VALUES (gen_random_uuid(), "
                        ":n, :n, :n, :n, :a, '{}', now(), now())"
                    ),
                    {"n": f"app{n:03}", "a": n % 2 == 0},
                )
        before = await rows("app_id, public_id, project_id, name, is_active")
        await run("upgrade", "014_app_kind_and_hosts")
        assert set(await rows("kind, allowed_hosts::text")) == {("mobile", "{}")}
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE apps SET kind='web', allowed_hosts='{a.example}' "
                    "WHERE app_id='app001'"
                )
            )
        await run("downgrade", "013_apps_live_unique_keys")
        assert await rows("app_id, public_id, project_id, name, is_active") == before
        await run("upgrade", "014_app_kind_and_hosts")
        assert await rows("app_id, public_id, project_id, name, is_active") == before
        assert set(await rows("kind")) == {("mobile",)}
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
