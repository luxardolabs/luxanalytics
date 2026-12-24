"""A web request's body is refused past the form limit before it is parsed; the API's is not."""

import base64
import json
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from starlette.types import Message

from app.core.middleware.form_body_limit import FORM_BODY_MAX_BYTES
from app.main import create_application
from app.models.app_model import App

pytestmark = pytest.mark.db

FORM = {"Content-Type": "application/x-www-form-urlencoded"}
OVER = b"&" * (FORM_BODY_MAX_BYTES + 1)
FORMS = [
    ("POST", "/login"),
    ("POST", "/apps/"),
    ("PUT", "/apps/test_app"),
    ("POST", "/set-app-context"),
]


async def _chunks() -> AsyncIterator[bytes]:
    """The same body with no Content-Length."""
    for start in range(0, len(OVER), 10_000):
        yield OVER[start : start + 10_000]


@pytest.mark.parametrize(("method", "path"), FORMS)
@pytest.mark.parametrize("streamed", [False, True], ids=["declared", "streamed"])
async def test_an_oversized_form_is_refused_before_the_sign_in_check(
    client: AsyncClient, method: str, path: str, streamed: bool
) -> None:
    answer = await client.request(
        method, path, content=_chunks() if streamed else OVER, headers=FORM
    )

    assert answer.status_code == 413
    assert "too large" in answer.json()["error"]


async def test_a_form_at_the_limit_reaches_its_route(
    dashboard_client: AsyncClient,
) -> None:
    fields = "name=Big&app_id=big_app&description="
    body = fields + "a" * (FORM_BODY_MAX_BYTES - len(fields))
    answer = await dashboard_client.post("/apps/", content=body, headers=FORM)

    assert answer.status_code == 200
    assert "Big" in answer.text


async def test_an_htmx_form_shows_the_refusal_as_a_notice(
    dashboard_client: AsyncClient,
) -> None:
    """HX-Reswap: none puts the card in the page's error region: the form keeps what was typed."""
    answer = await dashboard_client.post(
        "/apps/", content=OVER, headers={**FORM, "HX-Request": "true"}
    )

    assert answer.status_code == 413
    assert answer.headers["HX-Error-Swap"] == "true"
    assert answer.headers["HX-Reswap"] == "none"
    assert "at most 64 KB" in answer.text


async def test_an_ingest_body_past_the_form_limit_is_accepted(
    client: AsyncClient, sample_app: App
) -> None:
    event = {"name": "a", "timestamp": "2026-01-01T00:00:00Z", "metadata": {"n": "x"}}
    body = json.dumps([event] * 1000).encode()
    assert len(body) > FORM_BODY_MAX_BYTES
    token = base64.b64encode(b"test_public_id_12345678901:").decode()

    answer = await client.post(
        "/api/v1/events/1234567890123456",
        content=body,
        headers={"Authorization": f"Basic {token}"},
    )

    assert answer.status_code == 200


@pytest.mark.parametrize("path", ["/login", "/apps/", "/health", "/metrics", "/none"])
async def test_a_client_that_leaves_mid_body_is_no_server_error(path: str) -> None:
    """On the paths no request limit applies to as well."""
    incoming: list[Message] = [
        {"type": "http.request", "body": b"username=a&pass", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return incoming.pop(0) if len(incoming) > 1 else incoming[0]

    async def send(message: Message) -> None:
        sent.append(message)

    await create_application()(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"content-length", b"40")],
            "client": ("203.0.113.78", 1234),
            "server": ("localhost", 443),
        },
        receive,
        send,
    )

    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [499]
