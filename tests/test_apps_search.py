"""The apps page's search box, the text it searches for, and the toast after a create."""

import json
import re

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.db


async def _create(client: AsyncClient, app_id: str, name: str) -> str:
    answer = await client.post("/apps/", data={"app_id": app_id, "name": name})
    assert answer.status_code == 200, answer.text
    return str(json.loads(answer.headers["HX-Trigger"])["showtoast"]["message"])


async def test_the_search_box_loads_the_filtered_list(
    dashboard_client: AsyncClient,
) -> None:
    page = (await dashboard_client.get("/apps/")).text
    box = re.search(r'<input[^>]*name="q"[^>]*>', page)

    assert box is not None
    assert 'hx-get="/apps/list"' in box.group()
    assert 'hx-target="#apps-list"' in box.group()
    assert "input changed" in box.group()


@pytest.mark.parametrize(
    ("typed", "found"), [("my_app", "my_app"), ("100%", "pct"), ("MY_", "my_app")]
)
async def test_a_search_reads_its_text_literally(
    dashboard_client: AsyncClient, typed: str, found: str
) -> None:
    for app_id, name in (
        ("my_app", "First"),
        ("my-app", "Second"),
        ("pct", "100% Real"),
        ("decoy", "Decoy 100 other"),
    ):
        await _create(dashboard_client, app_id, name)

    listed = (await dashboard_client.get("/apps/list", params={"q": typed})).text

    ids = {i for i in ("my_app", "my-app", "pct", "decoy") if f"/apps/{i}/" in listed}
    assert ids == {found}


async def test_the_toast_names_the_app_as_it_was_stored(
    dashboard_client: AsyncClient,
) -> None:
    padded = " " * 9000 + "Padded"

    assert await _create(dashboard_client, "padded", padded) == "App 'Padded' created"


async def test_a_save_keeps_the_list_the_search_box_filtered(
    dashboard_client: AsyncClient,
) -> None:
    await _create(dashboard_client, "first_app", "First")
    await _create(dashboard_client, "other_app", "Other")
    form = (await dashboard_client.get("/apps/first_app/edit")).text
    assert 'hx-include="#q"' in form

    saved = await dashboard_client.put(
        "/apps/first_app", data={"name": "Renamed", "is_active": "true", "q": "first_"}
    )

    assert "Renamed" in saved.text
    assert "/apps/other_app/" not in saved.text


async def test_a_save_with_no_search_box_lists_every_app(
    dashboard_client: AsyncClient,
) -> None:
    await _create(dashboard_client, "first_app", "First")
    for typed in ("", "\x00"):
        saved = await dashboard_client.post(
            "/apps/", data={"app_id": f"new{len(typed)}", "name": "New", "q": typed}
        )
        assert "/apps/first_app/" in saved.text
