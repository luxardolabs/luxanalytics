"""The sign-in gate: the login budget, a session after its credential changed, what a request without a
session is answered, and what a signed-in page lets the browser keep."""

from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import create_application

LIMIT = int(settings.LOGIN_RATE_LIMIT.split("/")[0])
WRONG = {"username": "nobody", "password": "wrong"}
RIGHT = {
    "username": settings.DASHBOARD_USERNAME,
    "password": settings.DASHBOARD_PASSWORD,
}
PARTIAL = "/dashboard/overview/content"


async def _login(
    client: AsyncClient, ip: str, data: dict[str, str], path: str = "/login"
) -> Response:
    return await client.post(
        path, data=data, headers={"X-Forwarded-For": ip}, follow_redirects=False
    )


# ── The login budget ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.db
async def test_a_trailing_newline_opens_no_second_login_budget(
    client: AsyncClient,
) -> None:
    """`/login%0A` reaches the login route: a regex `$` matches before a final newline."""
    ip = "203.0.113.22"
    codes = [(await _login(client, ip, WRONG)).status_code for _ in range(LIMIT)]
    assert codes == [303] * LIMIT

    assert (await _login(client, ip, RIGHT, "/login%0A")).status_code == 429


REQUIRED = {
    "DATABASE_URL": "postgresql+asyncpg://u:p@h/d",
    "ALLOWED_HOSTS": "analytics.example.com",
    "DASHBOARD_PASSWORD": "a-long-random-production-password",
    "ENVIRONMENT": "test",
}


@pytest.mark.parametrize("value", ["", "5/min", "5", "0/minute", "5/minute;0/hour"])
def test_a_login_limit_that_limits_nothing_refuses_to_start(value: str) -> None:
    """slowapi drops a limit it cannot read and serves the route with none."""
    with pytest.raises(ValidationError, match="LOGIN_RATE_LIMIT"):
        Settings.model_validate({**REQUIRED, "LOGIN_RATE_LIMIT": value})


@pytest.mark.parametrize("value", ["5/minute", "5 per minute", "5/minute;20/hour"])
def test_a_readable_login_limit_starts(value: str) -> None:
    loaded = Settings.model_validate({**REQUIRED, "LOGIN_RATE_LIMIT": value})
    assert value == loaded.LOGIN_RATE_LIMIT


# ── A changed credential (FLEET-AUTH-SESSION-STANDARD §2.5) ──────────────────────────────────────


async def _after_restart(cookie: str) -> int:
    """The dashboard's answer to `cookie` from a newly built app on the current settings."""
    async with AsyncClient(
        transport=ASGITransport(app=create_application()),
        base_url="https://test",
        cookies={"analytics_session": cookie},
    ) as fresh:
        answer = await fresh.get("/dashboard/overview", follow_redirects=False)
        return answer.status_code


@pytest.mark.db
async def test_a_session_survives_a_restart(dashboard_client: AsyncClient) -> None:
    assert await _after_restart(dashboard_client.cookies["analytics_session"]) == 200


@pytest.mark.db
@pytest.mark.parametrize("name", ["DASHBOARD_PASSWORD", "DASHBOARD_USERNAME"])
async def test_a_changed_credential_ends_the_sessions_it_opened(
    dashboard_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    opened_before = dashboard_client.cookies["analytics_session"]
    monkeypatch.setattr(settings, name, "a-new-credential-after-the-leak")

    assert await _after_restart(opened_before) == 303


# ── A request without a session ──────────────────────────────────────────────────────────────────


def _next_of(login_url: str) -> str:
    parts = urlsplit(login_url)
    assert parts.path == "/login"
    return parse_qs(parts.query)["next"][0]


@pytest.mark.db
@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", PARTIAL), ("PUT", "/apps/test_app"), ("POST", "/set-app-context")],
)
async def test_an_htmx_request_is_sent_to_sign_in_and_back_to_its_page(
    client: AsyncClient, method: str, path: str
) -> None:
    """The next page is the one the request came from: the path asked for is a fragment, or takes
    no GET."""
    answer = await client.request(
        method,
        path,
        headers={
            "HX-Request": "true",
            "HX-Current-URL": "https://localhost/dashboard/events?hours=168&event_name=a%26b",
        },
        follow_redirects=False,
    )

    assert answer.status_code == 401
    assert _next_of(answer.headers["HX-Redirect"]) == (
        "/dashboard/events?hours=168&event_name=a%26b"
    )


@pytest.mark.db
@pytest.mark.parametrize(
    "current", ["", "https://[broken", "//evil.example/x", "https://localhost//evil"]
)
async def test_an_htmx_request_naming_no_page_returns_to_the_overview(
    client: AsyncClient, current: str
) -> None:
    answer = await client.get(
        PARTIAL, headers={"HX-Request": "true", "HX-Current-URL": current}
    )

    target = _next_of(answer.headers["HX-Redirect"])
    assert target == ("/x" if "evil.example" in current else "/dashboard/overview")


@pytest.mark.db
async def test_a_page_and_the_api_are_redirected_as_before(client: AsyncClient) -> None:
    page = await client.get("/dashboard/overview", follow_redirects=False)
    api = await client.get(
        "/api/v1/stats/overview",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert (page.status_code, api.status_code) == (303, 303)
    assert _next_of(page.headers["Location"]) == "/dashboard/overview"


# ── What the login form accepts ──────────────────────────────────────────────────────────────────


@pytest.mark.db
@pytest.mark.parametrize("field", ["username", "password", "next"])
async def test_a_lone_surrogate_in_the_form_is_a_failed_sign_in(
    client: AsyncClient, field: str
) -> None:
    """The client names the form's charset, and utf-7 decodes this to a lone surrogate."""
    values = {"username": "admin", "password": "wrong", "next": "/x", field: "+2AA-"}
    body = "".join(
        f'--B\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        for name, value in values.items()
    )
    answer = await client.post(
        "/login",
        content=f"{body}--B--\r\n".encode(),
        headers={
            "Content-Type": "multipart/form-data; boundary=B; charset=utf-7",
            "X-Forwarded-For": "203.0.113.51",
        },
        follow_redirects=False,
    )

    assert answer.status_code == 303
    assert "error=invalid" in answer.headers["Location"]


# ── What the browser may keep ────────────────────────────────────────────────────────────────────


@pytest.mark.db
async def test_a_signed_in_page_is_not_kept_by_the_browser(
    dashboard_client: AsyncClient,
) -> None:
    """The Back button would show it again after sign-out."""
    page = await dashboard_client.get("/dashboard/overview")
    static = await dashboard_client.get("/static/js/app.js")
    api = await dashboard_client.get("/api/v1/stats/overview")

    assert page.headers["Cache-Control"] == "no-store"
    assert "no-store" not in static.headers.get("Cache-Control", "")
    assert "Cache-Control" not in api.headers
