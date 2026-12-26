"""One caller, one visitor and one operator of a website: the rate budgets and what they keep of an
address, unusual page views, and unusual host names."""

import json
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis_client import get_redis_client
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event

pytestmark = pytest.mark.db

PROJECT = "7000000000000001"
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


def _batch(events: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "visitor_id": uuid4().hex,
        "session_id": "b" * 32,
        "events": [
            {
                "id": uuid4().hex,
                "type": "view",
                "view_id": "c" * 32,
                "timestamp": "2026-12-26T12:00:00.000Z",
                "path": "/about",
                **fields,
            }
            for _ in range(events)
        ],
    }


# ── one caller spends the site's whole budget ──


@pytest.mark.parametrize("prefixes", [1, 31], ids=["one-64", "a-56-holds-256"])
async def test_one_caller_cannot_have_the_sites_real_visits_refused(
    client: AsyncClient,
    site: App,
    monkeypatch: pytest.MonkeyPatch,
    prefixes: int,
) -> None:
    """The default limits. A home line's IPv6 /56 holds 256 /64s, each a budget of its own."""
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    url = f"/api/v2/web/{PROJECT}/events"
    codes = set()
    for prefix in range(prefixes):
        address = f"2001:db8:0:{prefix:x}::1"
        for _ in range(100):
            answer = await client.post(
                url, json=_batch(20), headers={**HEADERS, "X-Forwarded-For": address}
            )
            codes.add(answer.status_code)
    visit = await client.post(
        url, json=_batch(), headers={**HEADERS, "X-Forwarded-For": "198.51.100.7"}
    )
    assert visit.status_code == 204, (visit.status_code, visit.text, codes)


# ── the address kept outside the process ──


async def test_the_login_limit_keeps_no_address_either(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    await client.post(
        "/login",
        data={"username": "x", "password": "y"},
        headers={"X-Forwarded-For": "203.0.113.78"},
    )
    redis_client = await get_redis_client()
    assert redis_client is not None
    keys = [str(key) async for key in redis_client.scan_iter()]
    assert keys, "control: the limits are counted in Redis"
    assert not [key for key in keys if "203.0.113.78" in key], keys


async def test_the_visitors_address_is_not_written_to_redis(
    client: AsyncClient, site: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    answer = await client.post(
        f"/api/v2/web/{PROJECT}/events",
        json=_batch(),
        headers={**HEADERS, "X-Forwarded-For": "203.0.113.77"},
    )
    assert answer.status_code == 204
    redis_client = await get_redis_client()
    assert redis_client is not None
    keys = sorted([str(key) async for key in redis_client.scan_iter()])
    assert keys, "control: the limits are counted in Redis"
    assert not [key for key in keys if "203.0.113.77" in key], keys


# ── what a visitor's own address bar can hold ──


@pytest.mark.parametrize(
    "fields",
    [
        {"utm_source": "mail"},
        {"utm_source": "   "},
        {"utm_term": "\u202e\x07"},
        {"path": "/%00/%ff/%F0%9F%98%80"},
        {"path": "/" + "%F0%9F%98%80" * 160},
        {"referrer_host": "xn--mnchen-3ya.example"},
        {"referrer_host": "my_host.example"},
        {"referrer_host": "[::1]"},
        {"timestamp": "2031-01-01T00:00:00.000Z"},
    ],
    ids=lambda fields: ascii(next(iter(fields.values())))[:24],
)
async def test_a_real_page_view_is_kept(
    client: AsyncClient, db: AsyncSession, site: App, fields: dict[str, Any]
) -> None:
    answer = await client.post(
        f"/api/v2/web/{PROJECT}/events", json=_batch(**fields), headers=HEADERS
    )
    stored = await db.scalar(select(func.count()).select_from(Event))
    assert (answer.status_code, stored) == (204, 1), answer.text


# ── the Apps form ──


async def _create(client: AsyncClient, hosts: str) -> tuple[int, str]:
    answer = await client.post(
        "/apps/",
        data={"name": "S", "app_id": "site", "kind": "web", "allowed_hosts": hosts},
    )
    return answer.status_code, answer.text


@pytest.mark.parametrize(
    ("hosts", "code"),
    [
        (" ".join(f"h{n}.example.com" for n in range(20)), 200),
        (" ".join(f"h{n}.example.com" for n in range(21)), 400),
        ("www.m\u00fcnchen.example", 400),
        ("xn--mnchen-3ya.example", 200),
        ("www.example.com:8443", 400),
        ("www.example.com\nexample.com", 200),
    ],
    ids=["20", "21", "idn", "punycode", "port", "lines"],
)
async def test_the_form_answers_unusual_hosts(
    dashboard_client: AsyncClient, hosts: str, code: int
) -> None:
    status, text = await _create(dashboard_client, hosts)
    assert status == code, text[-600:]


# ── v1 beside a website ──


async def test_v1_does_not_take_a_websites_beacon_batch(
    client: AsyncClient, db: AsyncSession, site: App
) -> None:
    answer = await client.post(
        f"/api/v1/events/{PROJECT}", content=json.dumps(_batch()), headers=HEADERS
    )
    assert answer.status_code == 401, answer.text
    assert await db.scalar(select(func.count()).select_from(Event)) == 0
