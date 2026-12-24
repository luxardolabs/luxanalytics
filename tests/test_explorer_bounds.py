"""The explorer reads a bounded part of each event: a client chooses how many properties it sends."""

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.event_crud import EXPLORED_KEYS_PER_EVENT, EXPLORED_VALUE_LENGTH
from app.models.event_model import Event
from app.services.core.analytics_core_service import (
    PATTERN_KEYS_SHOWN,
    PATTERNS_SHOWN,
    AnalyticsCoreService,
)

pytestmark = pytest.mark.db

APP = "explored_app"


async def _store(db: AsyncSession, *stored: Mapping[str, object]) -> None:
    now = datetime.now(UTC)
    await db.execute(
        insert(Event),
        [
            {
                "id": uuid4(),
                "app_id": APP,
                "name": "probe",
                "timestamp": now,
                "received_at": now,
                "platform": "ios",
                "properties": properties,
            }
            for properties in stored
        ],
    )


async def test_events_with_many_keys_are_analysed_in_bounded_time(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    await _store(db, *({f"k{n}_{i}": "1" for i in range(5000)} for n in range(20)))

    analysis = await AnalyticsCoreService(db).get_metadata_analysis(APP, 24)
    started = time.process_time()
    page = await dashboard_client.get(f"/dashboard/explorer/content?app_id={APP}")
    spent = time.process_time() - started

    assert analysis["key_count"] == 20 * EXPLORED_KEYS_PER_EVENT
    pattern = analysis["event_patterns"]["probe"]
    assert len(pattern["json_keys"]) == PATTERN_KEYS_SHOWN
    assert pattern["key_count"] == analysis["key_count"]
    assert page.status_code == 200
    assert f"first {PATTERN_KEYS_SHOWN} of {pattern['key_count']}" in page.text
    assert len(page.content) < 500_000
    assert spent < 2


async def test_a_long_value_is_shortened_and_a_short_one_is_not(
    db: AsyncSession,
) -> None:
    await _store(db, {"long": "é" * 9000, "short": "whole", "count": 3, "flag": True})

    analysis = await AnalyticsCoreService(db).get_metadata_analysis(APP, 24)

    assert analysis["event_patterns"]["probe"]["examples"] == [
        {
            "long": "é" * EXPLORED_VALUE_LENGTH,
            "short": "whole",
            "count": 3,
            "flag": True,
        }
    ]
    assert analysis["key_types"]["count"] == ["int"]


@pytest.mark.parametrize("key", [".", "..", "\u200b"])
async def test_a_key_no_link_can_reach_is_shown_as_text(
    dashboard_client: AsyncClient, db: AsyncSession, key: str
) -> None:
    """A browser resolves a dot segment before it sends the request: another page answers."""
    await _store(db, {key: "x", "plain": "y"})
    page = await dashboard_client.get(f"/dashboard/explorer/content?app_id={APP}")

    links = [part.split('"')[0] for part in page.text.split('hx-get="')[1:]]
    assert links
    assert {link.partition("?")[0] for link in links} == {
        "/dashboard/explorer/key/plain"
    }


async def test_the_page_is_bounded_however_many_event_types_there_are(
    dashboard_client: AsyncClient, db: AsyncSession
) -> None:
    """A client names its own events and keys, and a key is percent-encoded into a link."""
    now = datetime.now(UTC)
    keys = {f"{i:03d}{'漢' * 200}": "漢" * 200 for i in range(100)}
    keys |= {f"{i:03d}{'k' * 200}": "漢" * 200 for i in range(200)}
    await db.execute(
        insert(Event),
        [
            {
                "id": uuid4(),
                "app_id": APP,
                "name": f"type_{i if i < 400 else 0}",
                "timestamp": now,
                "received_at": now,
                "platform": "ios",
                "properties": keys,
            }
            for i in range(500)
        ],
    )

    analysis = await AnalyticsCoreService(db).get_metadata_analysis(APP, 24)
    page = await dashboard_client.get(f"/dashboard/explorer/content?app_id={APP}")

    assert analysis["pattern_count"] == 400
    assert len(analysis["event_patterns"]) == PATTERNS_SHOWN
    assert next(iter(analysis["event_patterns"])) == "type_0"
    assert f"the {PATTERNS_SHOWN} commonest of 400" in page.text
    assert len(page.content) < 5_000_000
