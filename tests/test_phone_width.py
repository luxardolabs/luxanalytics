"""What a phone shows of the bar and of a long list's pages. A browser measures the widths
(tests/browser/journeys.py)."""

import re
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_model import Event

pytestmark = pytest.mark.db


async def test_every_link_of_the_bar_is_offered_at_every_width(
    dashboard_client: AsyncClient,
) -> None:
    page = (await dashboard_client.get("/dashboard/events")).text
    manage = page.split('<nav aria-label="Manage"', 1)[1]
    assert "hidden" not in manage.split(">", 1)[0]
    assert "/health" in manage.split("</nav>")[0]


async def test_the_pages_of_many_events_scroll_in_their_own_row(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await db.execute(
        insert(Event),
        [{"app_id": "a", "name": "tick", "timestamp": now} for _ in range(300)],
    )
    page = (await dashboard_client.get("/dashboard/events?app_id=a&hours=0")).text
    assert "page=2" in page
    assert re.search(r'<div class="overflow-x-auto">\s*<nav', page)
