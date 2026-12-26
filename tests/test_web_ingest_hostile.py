"""What a hostile caller, a hostile page or a careless operator does to the web ingest."""

import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.user_agent import browser_from
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.schemas.web_event_schema import WEB_BODY_MAX_BYTES

pytestmark = pytest.mark.db

PROJECT = "7000000000000001"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)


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


def _batch(session: str = "b" * 32, **fields: Any) -> dict[str, Any]:
    return {
        "visitor_id": "a" * 32,
        "session_id": session,
        "locale": "en-US",
        "events": [
            {
                "id": uuid4().hex,
                "type": "view",
                "view_id": "c" * 32,
                "timestamp": "2026-12-26T12:00:00.000Z",
                "path": "/about",
                **fields,
            }
        ],
    }


HEADERS = {"User-Agent": CHROME, "Origin": "https://www.example.com"}


# ── A body is read only for a page of the site ──


async def _raw(client: AsyncClient, project: str, body: bytes) -> int:
    answer = await client.post(
        f"/api/v2/web/{project}/events", content=body, headers=HEADERS
    )
    return answer.status_code


async def test_a_body_is_parsed_only_once_the_site_is_known(
    client: AsyncClient, site: App
) -> None:
    """Parsing costs many times a body's size in memory, so a caller no site knows gets none."""
    assert await _raw(client, "7000000000000009", b"{not json") == 404
    assert await _raw(client, PROJECT, b"{not json") == 400
    assert await _raw(client, PROJECT, b"[" * 60_000) == 400


async def test_a_body_over_the_limit_is_refused_unparsed(
    client: AsyncClient, site: App
) -> None:
    assert await _raw(client, PROJECT, b"{" + b" " * WEB_BODY_MAX_BYTES) == 413


# ── the dashboard over hostile website events ──

HOSTILE = [
    "/<script>alert(1)</script>",
    "/\"onload='x'",
    "/{{7*7}}",
    "/\u202e\u200b",
    "/a\nb\t\x01\x7f",
    "/" + "x" * 1999,
    "/" + "\U0001f600" * 1999,
    "//evil.example/%00%ff",
    "/a",
    "/b",
    "/a",
    "/",
]
PAGES = [
    "overview",
    "events",
    "devices",
    "errors",
    "performance",
    "features",
    "journey",
    "feedback",
    "explorer",
]


async def test_every_dashboard_page_renders_hostile_website_events(
    dashboard_client: AsyncClient, db: AsyncSession, site: App
) -> None:
    from app.main import app as application

    client = dashboard_client
    now = time.time()
    for i, path in enumerate(HOSTILE):
        for kind in ("view", "leave"):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 900 + i * 20))
            batch = _batch(
                path=path,
                type=kind,
                timestamp=stamp,
                utm_source="<img src=x onerror=alert(2)>",
                utm_campaign="\u202e\x01",
                visible_ms=5,
                cls=1e-9,
            )
            batch["user_id"] = "<b>u</b>"
            batch["locale"] = "<i>l</i>"
            batch["timezone"] = "<u>tz</u>"
            batch["screen_resolution"] = "NaNxInfinity"
            answer = await client.post(
                f"/api/v2/web/{PROJECT}/events", json=batch, headers=HEADERS
            )
            assert answer.status_code == 204, (path, answer.text)
    stored = list((await db.execute(select(Event))).scalars())
    assert len(stored) == 2 * len(HOSTILE)

    urls = ["/apps/export/json", "/apps/list", "/apps/www/detail"]
    for page in PAGES:
        for part in ("page", "content"):
            base = str(application.url_path_for(f"dashboard.{page}.{part}"))
            urls += [f"{base}?hours=24&app_id={app}" for app in ("www", "")]
    for part in ("timeline", "event_types", "top_screens"):
        urls.append(str(application.url_path_for(f"dashboard.overview.{part}")))
    for name, values in {
        "dashboard.events.detail_panel": {"event_id": str(stored[0].id)},
        "dashboard.users.profile_panel": {"user_id": "%3Cb%3Eu%3C%2Fb%3E"},
        "dashboard.sessions.detail_panel": {"session_id": "b" * 32},
    }.items():
        urls.append(str(application.url_path_for(name, **values)))
    bad: list[Any] = []
    shown = 0
    for url in urls:
        answer = await client.get(url)
        shown += "evil.example" in answer.text
        if answer.status_code != 200:
            bad.append((url, answer.status_code))
        if "html" in answer.headers["content-type"]:
            for raw in (
                "<script>alert(1)",
                "<img src=x",
                "<b>u</b>",
                "<i>l</i>",
                "/49<",
            ):
                if raw in answer.text:
                    bad.append((url, raw))
    assert shown > 3, "control: the hostile events are on the pages read"
    assert not bad, bad


# ── the location file replaced as the docs say (monthly) ──

GEO_SCRIPT = r"""
import os, sys
from app.core.config import settings
from app.core import geoip

def ctl(t, n):
    ext = b""
    if t > 7:
        first, ext = 0, bytes([t - 7])
    else:
        first = t << 5
    assert n < 29
    return bytes([first | n]) + ext
def s(x):
    b = x.encode()
    return ctl(2, len(b)) + b
def u(t, x):
    b = x.to_bytes(8, "big").lstrip(b"\0")
    return ctl(t, len(b)) + b
def m(d):
    return ctl(7, len(d)) + b"".join(s(k) + v for k, v in d.items())
def build(code, pad):
    rec = m({"country": m({"iso_code": s(code)})})
    data = b"\0" * pad + rec
    p = (1 + 16 + pad).to_bytes(3, "big")
    meta = m({"binary_format_major_version": u(5, 2), "binary_format_minor_version": u(5, 0),
        "build_epoch": u(9, 1700000000), "database_type": s("City"),
        "description": m({"en": s("x")}), "ip_version": u(5, 4),
        "languages": ctl(11, 1) + s("en"), "node_count": u(6, 1), "record_size": u(5, 24)})
    return p + p + b"\0" * 16 + data + b"\xab\xcd\xefMaxMind.com" + meta

path = sys.argv[1]
with open(path, "wb") as f:
    f.write(build("US", 200000))
settings.GEOIP_DB_PATH = path
print("before", geoip.locate("203.0.113.1").country, flush=True)
target = path + ".new" if sys.argv[2] == "control" else path
with open(target, "wb") as f:  # `cp new city.mmdb` opens the mounted file the same way
    f.write(build("FR", 100000)[:50000])
    f.flush()
    print("during", geoip.locate("203.0.113.1").country, flush=True)
if target != path:
    os.replace(target, path)
print("after", geoip.locate("203.0.113.1").country, flush=True)
"""


@pytest.mark.parametrize("how", ["control", "overwrite"])
def test_replacing_the_location_file_does_not_kill_the_app(
    tmp_path: Path, how: str
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", GEO_SCRIPT, str(tmp_path / "city.mmdb"), how],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(Path(__file__).parents[1]),
    )
    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr[-1500:])


# ── the address in the log ──


async def test_a_visitor_over_the_request_limit_is_not_logged_by_address(
    client: AsyncClient,
    site: App,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    headers = {**HEADERS, "X-Forwarded-For": "203.0.113.77"}
    codes = []
    with caplog.at_level(logging.INFO):
        for _ in range(settings.RATE_LIMIT_REQUESTS + 1):
            answer = await client.post(
                f"/api/v2/web/{PROJECT}/events", json=_batch(), headers=headers
            )
            codes.append(answer.status_code)
    lines = [
        (r.levelname, r.getMessage(), vars(r).get("client_ip"))
        for r in caplog.records
        if "203.0.113.77" in str(vars(r))
    ]
    assert not lines, (codes[-1], lines)


# ── people's browsers ──

IOS = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko)"
)
BLINK = "AppleWebKit/537.36 (KHTML, like Gecko)"
PEOPLE = {
    "cubot phone": f"Mozilla/5.0 (Linux; Android 11; CUBOT NOTE 20) {BLINK} Chrome/120.0.0.0 Mobile Safari/537.36",
    "facebook ios": f"{IOS} Mobile/15E148 [FBAN/FBIOS;FBAV/470.0.0.39.99;FBBV/1;FBDV/iPhone14,2;FBMD/iPhone;FBSN/iOS;FBSV/17.5;FBSS/3;FBID/phone;FBLC/en_US;FBOP/5]",
    "instagram": f"{IOS} Mobile/15E148 Instagram 333.0.0.31.91 (iPhone14,2; iOS 17_5; en_US; en; scale=3.00; 1170x2532; 1)",
    "linkedin app": f"{IOS} Mobile/15E148 [LinkedInApp]/9.29.1",
    "ios webview": f"{IOS} Mobile/15E148",
    "pinterest app": f"{IOS} Mobile/15E148 [Pinterest/iOS]",
    "google app": f"{IOS} GSA/320.0.0 Mobile/15E148 Safari/604.1",
    "duckduckgo": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15 Ddg/17.5",
    "firefox linux": "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0",
    "chromeos": f"Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) {BLINK} Chrome/140.0.0.0 Safari/537.36",
    "silk": f"Mozilla/5.0 (Linux; Android 11; KFTRWI) {BLINK} Silk/120.4.1 like Chrome/120.0.0.0 Safari/537.36",
    "samsung": f"Mozilla/5.0 (Linux; Android 14; SAMSUNG SM-S918B) {BLINK} SamsungBrowser/25.0 Chrome/121.0.0.0 Mobile Safari/537.36",
    "android webview": f"Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/UQ1A; wv) {BLINK} Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36",
    "edge": f"{CHROME} Edg/140.0.0.0",
    "openbsd": "Mozilla/5.0 (X11; OpenBSD amd64; rv:140.0) Gecko/20100101 Firefox/140.0",
}


def test_a_persons_browser_is_counted() -> None:
    dropped = [name for name, agent in PEOPLE.items() if browser_from(agent) is None]
    assert not dropped, dropped


# ── a tag the beacon cut inside an emoji ──


@pytest.mark.parametrize("tail", ["", "\\ud83d"], ids=["control", "cut-emoji"])
async def test_a_view_survives_a_utm_tag_cut_inside_an_emoji(
    client: AsyncClient, db: AsyncSession, site: App, tail: str
) -> None:
    body = json.dumps(_batch(utm_source="TAG")).replace("TAG", "x" * 199 + tail)
    answer = await client.post(
        f"/api/v2/web/{PROJECT}/events",
        content=body,
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert answer.status_code == 204, answer.text
