"""The devices row is the install's latest context: every column is refreshed, and only by events
that were stored."""

import base64
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_model import App
from app.models.device_model import Device
from app.models.event_model import Event
from app.services.core.analytics_core_service import AnalyticsCoreService

pytestmark = pytest.mark.db

AUTH = base64.b64encode(b"test_public_id_12345678901:").decode()


async def _send(client: AsyncClient, event_id: str, **metadata: str) -> int:
    answer = await client.post(
        "/api/v1/events/1234567890123456",
        json={
            "id": event_id,
            "name": "probe",
            "timestamp": datetime.now(UTC).isoformat(),
            "metadata": {"device_id": "phone", **metadata},
        },
        headers={"Authorization": f"Basic {AUTH}"},
    )
    assert answer.status_code == 200, answer.text
    return int(answer.json()["duplicates"])


async def _device(db: AsyncSession) -> Device:
    row = await db.execute(select(Device).execution_options(populate_existing=True))
    return row.scalar_one()


@pytest.mark.parametrize("key", ["device_type", "platform", "locale"])
async def test_a_later_event_refreshes_the_value(
    client: AsyncClient, db: AsyncSession, sample_app: App, key: str
) -> None:
    await _send(client, "a", **{key: "first"})
    await _send(client, "b", **{key: "second"})

    assert getattr(await _device(db), key) == "second"


async def test_a_platform_not_sent_is_ios_until_one_is_and_is_never_erased(
    client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    await _send(client, "a")
    assert (await _device(db)).platform == "ios"

    await _send(client, "b", platform="visionos")
    await _send(client, "c")

    assert (await _device(db)).platform == "visionos"
    # The event that sent none is stored with the default.
    stored = (
        await db.execute(select(Event.platform).where(Event.client_event_id == "c"))
    ).scalar_one()
    assert stored == "ios"


async def test_resending_a_stored_event_does_not_take_the_device_back(
    client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    await _send(client, "a", app_version="1.0")
    await _send(client, "b", app_version="2.0")

    assert await _send(client, "a", app_version="1.0") == 1
    assert (await _device(db)).app_version == "2.0"


@pytest.mark.parametrize("key", ["device_type", "platform", "locale"])
async def test_a_value_sent_empty_is_one_not_sent(
    client: AsyncClient, db: AsyncSession, sample_app: App, key: str
) -> None:
    """In a later batch, and later in the same one."""
    await _send(client, "a", **{key: "known"})
    await _send(client, "b", **{key: ""})
    assert getattr(await _device(db), key) == "known"

    now = datetime.now(UTC)
    answer = await client.post(
        "/api/v1/events/1234567890123456",
        json=[
            {
                "name": "probe",
                "timestamp": (now + timedelta(seconds=i)).isoformat(),
                "metadata": {"device_id": "phone", key: value},
            }
            for i, value in enumerate(["newer", ""])
        ],
        headers={"Authorization": f"Basic {AUTH}"},
    )
    assert answer.status_code == 200
    assert getattr(await _device(db), key) == "newer"


async def test_events_of_one_second_keep_the_order_they_were_sent_in(
    client: AsyncClient, db: AsyncSession, sample_app: App
) -> None:
    """The SDK stamps whole seconds, and the rows are inserted in client-id order."""
    second = datetime.now(UTC).replace(microsecond=0).isoformat()
    walk = [f"screen_{i}" for i in range(20)]
    answer = await client.post(
        "/api/v1/events/1234567890123456",
        json=[
            {
                "id": str(uuid4()),
                "name": "screen_viewed",
                "timestamp": second,
                "session_id": "s1",
                "metadata": {"screen": screen},
            }
            for screen in walk
        ],
        headers={"Authorization": f"Basic {AUTH}"},
    )
    assert answer.status_code == 200

    detail = await AnalyticsCoreService(db).get_session_detail("s1", "test_app")
    journey = await AnalyticsCoreService(db).get_user_journey_analytics("test_app", 24)

    assert detail["screen_flow"] == walk
    assert journey["entry_points"] == [("screen_0", 1)]
