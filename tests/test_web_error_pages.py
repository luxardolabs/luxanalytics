"""What a person sees when the dashboard refuses a request: a page or a notice, never raw JSON. A
client that is no browser keeps its JSON."""

import json

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.core.config import settings
from app.main import create_application
from app.models.app_model import App

BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
HX = {"HX-Request": "true", "Accept": "*/*"}
SIGN_INS = int(settings.LOGIN_RATE_LIMIT.split("/")[0])


def _assert_page(response: Response, status: int, text: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text
    assert text in response.text
    assert "content-security-policy" in response.headers


def _assert_notice(response: Response, status: int, text: str) -> None:
    """Shown in the page's error region: what the request aimed at stays as it was."""
    assert response.status_code == status
    assert response.headers["hx-error-swap"] == "true"
    assert response.headers["hx-reswap"] == "none"
    assert "<html" not in response.text
    assert text in response.text


@pytest.mark.db
async def test_too_many_sign_in_tries_is_a_page(client: AsyncClient) -> None:
    headers = {**BROWSER, "X-Forwarded-For": "203.0.113.70"}
    bad = {"username": "nobody", "password": "wrong"}
    for _ in range(SIGN_INS):
        assert (
            await client.post("/login", data=bad, headers=headers)
        ).status_code == 303
    refused = await client.post("/login", data=bad, headers=headers)
    _assert_page(refused, 429, "Too many tries")
    assert int(refused.headers["retry-after"]) > 0
    plain = await client.post("/login", data=bad, headers={**headers, "Accept": "*/*"})
    assert plain.status_code == 429
    assert plain.headers["content-type"] == "application/json"


async def test_an_address_with_no_page_is_a_page(client: AsyncClient) -> None:
    _assert_page(await client.get("/nope", headers=BROWSER), 404, "no page here")


@pytest.mark.db
async def test_an_app_that_does_not_exist_is_a_page(
    dashboard_client: AsyncClient,
) -> None:
    response = await dashboard_client.get("/apps/no_such_app/detail", headers=BROWSER)
    _assert_page(response, 404, "no page here")
    assert "no_such_app" not in response.text


@pytest.mark.db
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_a_panel_of_something_gone_is_a_notice(
    dashboard_client: AsyncClient, method: str
) -> None:
    path = "/apps/no_such_app" + ("/edit" if method == "GET" else "")
    data = {"name": "x"} if method == "PUT" else None
    response = await dashboard_client.request(method, path, headers=HX, data=data)
    _assert_notice(response, 404, "no longer here")


@pytest.mark.parametrize("path", ["/nope", "/static/nope.js"])
async def test_control_a_client_that_is_no_browser_keeps_its_json(
    client: AsyncClient, path: str
) -> None:
    response = await client.get(path, headers={"Accept": "*/*"})
    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


async def test_the_request_limit_is_a_page_a_notice_or_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 1)
    transport = ASGITransport(app=create_application())
    async with AsyncClient(transport=transport, base_url="https://localhost") as client:
        assert (await client.get("/login")).status_code == 200
        page = await client.get("/login", headers=BROWSER)
        notice = await client.get("/login", headers=HX)
        plain = await client.get("/login", headers={"Accept": "*/*"})
        api = await client.get("/api/v1/events/stats", headers=BROWSER)
    _assert_page(page, 429, "Too many tries")
    _assert_notice(notice, 429, "Too many requests")
    for response in (page, notice):
        assert int(response.headers["retry-after"]) > 0
        assert response.headers["x-ratelimit-limit"] == "1"
    for response in (plain, api):
        assert response.status_code == 429
        assert response.json()["error"] == "Rate limit exceeded"


@pytest.mark.db
async def test_a_saved_form_closes_its_panel_and_a_refused_one_stays(
    dashboard_client: AsyncClient, sample_app: App
) -> None:
    saved = await dashboard_client.put(
        f"/apps/{sample_app.app_id}", data={"name": "Renamed", "is_active": "on"}
    )
    assert saved.status_code == 200
    assert "closepanel" in json.loads(saved.headers["hx-trigger"])
    refused = await dashboard_client.put(
        f"/apps/{sample_app.app_id}", data={"name": "", "is_active": "on"}
    )
    assert refused.status_code == 400
    assert "hx-trigger" not in refused.headers
    panel = await dashboard_client.get(f"/apps/{sample_app.app_id}/edit")
    assert "@closepanel.window=" in panel.text
