"""A website is registered in Apps with the hosts its pages are served from, and its panel gives the
script tag and the endpoint its proxy needs."""

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_model import App
from app.models.enum_model import AppKind

pytestmark = pytest.mark.db


async def _create(client: AsyncClient, hosts: str, kind: str = "web") -> Response:
    return await client.post(
        "/apps/",
        data={"name": "Site", "app_id": "site", "kind": kind, "allowed_hosts": hosts},
    )


async def _app(db: AsyncSession) -> App:
    return (await db.execute(select(App).where(App.app_id == "site"))).scalar_one()


async def test_a_website_keeps_its_hosts_and_its_panel_shows_the_setup(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    created = await _create(
        dashboard_client, "WWW.Example.com, example.com www.example.com"
    )
    assert created.status_code == 200
    app = await _app(db)
    assert app.kind is AppKind.WEB
    assert app.allowed_hosts == ["www.example.com", "example.com"]

    panel = (await dashboard_client.get("/apps/site/detail")).text
    assert '&lt;script defer src="/_lx/b.js"&gt;&lt;/script&gt;' in panel
    assert f"/api/v2/web/{app.project_id}/events" in panel
    dsn = f"{app.public_id}@test/api/v2/web/{app.project_id}/events"
    assert dsn in panel
    assert "iOS" not in panel


async def test_an_app_is_a_mobile_app_unless_it_says_otherwise(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    data = {"name": "Phone", "app_id": "site"}
    assert (await dashboard_client.post("/apps/", data=data)).status_code == 200
    app = await _app(db)
    assert (app.kind, app.allowed_hosts) == (AppKind.MOBILE, [])
    assert "DSN" in (await dashboard_client.get("/apps/site/detail")).text
    assert "allowed_hosts" not in (await dashboard_client.get("/apps/site/edit")).text


@pytest.mark.parametrize(
    "hosts", ["", "https://www.example.com", "*", "a/b", "-x.example"]
)
async def test_a_website_without_usable_hosts_is_refused(
    dashboard_client: AsyncClient, hosts: str
) -> None:
    refused = await _create(dashboard_client, hosts)
    assert refused.status_code == 400
    assert "host name" in refused.text


async def test_the_hosts_can_be_changed_but_not_emptied(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    await _create(dashboard_client, "www.example.com")
    form = {"name": "Site", "is_active": "on", "allowed_hosts": "new.example.com"}
    assert (await dashboard_client.put("/apps/site", data=form)).status_code == 200
    app = await _app(db)
    await db.refresh(app)
    assert app.allowed_hosts == ["new.example.com"]

    form["allowed_hosts"] = ""
    assert (await dashboard_client.put("/apps/site", data=form)).status_code == 400
    await db.refresh(app)
    assert app.allowed_hosts == ["new.example.com"]
