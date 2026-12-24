"""What one request and one event may carry: the metadata entries of a request are counted before they
are validated, and an event's values are cut, then its properties dropped, to a bounded row."""

import base64
import hashlib
import hmac
import json
import time
import zlib
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_model import App
from app.models.device_model import Device
from app.models.event_model import Event
from app.schemas.event_schema import (
    PROPERTIES_MAX_BYTES,
    PROPERTY_VALUE_MAX_BYTES,
    TEXT_VALUE_MAX_BYTES,
    EventCreate,
)
from app.services.core.event_core_service import (
    MAX_REQUEST_METADATA_ENTRIES,
    TooManyMetadataEntries,
    events_from_payload,
)

PROJECT = "1234567890123456"
PUBLIC_ID = "test_public_id_12345678901"
KEY_ID = "test_app"
NOW = "2026-01-01T00:00:00Z"


def _event(metadata: dict[str, object], **over: object) -> dict[str, object]:
    return {"name": "probe", "timestamp": NOW, "metadata": metadata, **over}


def _entries(count: int, value: object = "1") -> dict[str, object]:
    return {format(i, "x"): value for i in range(count)}


def _properties_size(event: EventCreate) -> int:
    return sum(len(k.encode()) + len(v.encode()) for k, v in event.metadata.items())


# ── A request ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["one event", "events", "list"])
def test_a_request_past_the_entry_limit_is_refused_before_validation(
    shape: str,
) -> None:
    """Number values are invalid: validating them would raise one error for each."""
    half = MAX_REQUEST_METADATA_ENTRIES // 2 + 1
    events = [_event(_entries(half, 1)), _event(_entries(half, 1))]
    payload: object = {
        "one event": _event(_entries(2 * half, 1)),
        "events": {"events": events},
        "list": events,
    }[shape]

    with pytest.raises(TooManyMetadataEntries, match=str(MAX_REQUEST_METADATA_ENTRIES)):
        events_from_payload(payload)


def test_a_full_batch_of_fifty_entries_an_event_is_accepted() -> None:
    batch = [_event(_entries(50)) for _ in range(1000)]

    assert len(events_from_payload({"events": batch})) == 1000


def _dsn_headers() -> dict[str, str]:
    token = base64.b64encode(f"{PUBLIC_ID}:".encode()).decode()
    return {"Authorization": f"Basic {token}", "Content-Encoding": "deflate"}


def _signed(body: bytes) -> dict[str, str]:
    stamp = str(int(time.time()))
    secret = settings.hmac_keys_dict[KEY_ID].encode()
    signature = hmac.new(secret, body + stamp.encode(), hashlib.sha256).hexdigest()
    return {
        "X-HMAC-Signature": signature,
        "X-Key-ID": KEY_ID,
        "X-Timestamp": stamp,
    }


@pytest.mark.db
@pytest.mark.parametrize("version", ["v1", "v2"])
async def test_the_refusal_is_the_413_a_client_splits_its_batch_on(
    client: AsyncClient, db: AsyncSession, sample_app: App, version: str
) -> None:
    body = json.dumps(_event(_entries(MAX_REQUEST_METADATA_ENTRIES + 1))).encode()

    answer = await client.post(
        f"/api/{version}/events/{PROJECT}",
        content=zlib.compress(body),
        headers=_dsn_headers(),
    )

    assert answer.status_code == 413
    # v1's oversized-body answer is {"error": <text>}; v2's is the one error model.
    message = answer.json()["error" if version == "v1" else "message"]
    assert message.startswith("Too many metadata entries")
    assert (await db.execute(select(func.count(Event.id)))).scalar_one() == 0


@pytest.mark.db
async def test_a_refused_signed_request_is_not_remembered_as_stored(
    client: AsyncClient, sample_app: App
) -> None:
    """A signature marked as stored answers the client's retry with a 200 duplicate, and its events
    would be lost."""
    body = json.dumps(_event(_entries(MAX_REQUEST_METADATA_ENTRIES + 1))).encode()
    headers = _signed(body)

    answers = [
        (
            await client.post("/api/v1/events/", content=body, headers=headers)
        ).status_code
        for _ in range(2)
    ]

    assert answers == [413, 413]


# ── An event ─────────────────────────────────────────────────────────────────────────────────────


def test_a_long_property_is_cut_on_a_character_boundary() -> None:
    event = EventCreate.model_validate(_event({"note": "é" * PROPERTY_VALUE_MAX_BYTES}))

    assert event.metadata["note"] == "é" * (PROPERTY_VALUE_MAX_BYTES // 2)


def test_a_property_at_the_limit_is_kept_whole() -> None:
    value = "a" * PROPERTY_VALUE_MAX_BYTES
    event = EventCreate.model_validate(_event({"note": value}))

    assert event.metadata == {"note": value}


@pytest.mark.parametrize(
    "metadata",
    [
        {f"k{i}": "a" * PROPERTY_VALUE_MAX_BYTES for i in range(20)},
        _entries(40_000),
        {"k" * 200_000: "1", "short": "kept"},
    ],
    ids=["long values", "many keys", "a long key"],
)
def test_an_events_properties_are_bounded_in_total(metadata: dict[str, object]) -> None:
    event = EventCreate.model_validate(_event(metadata))

    assert 0 < _properties_size(event) <= PROPERTIES_MAX_BYTES


def test_what_the_pages_read_is_kept_whatever_else_an_event_carries() -> None:
    filler = {f"k{i}": "a" * PROPERTY_VALUE_MAX_BYTES for i in range(20)}
    read = {"screen": "home", "device_id": "phone", "is_testflight": "true"}
    event = EventCreate.model_validate(_event({**filler, **read}))

    assert read.items() <= event.metadata.items()


@pytest.mark.db
@pytest.mark.parametrize(
    ("sent", "column"),
    [
        ("device_model", "device_model"),
        ("system_version", "os_version"),
        ("app_version", "app_version"),
        ("build_number", "build_number"),
        ("screen_resolution", "screen_resolution"),
        ("locale", "locale"),
        ("timezone", "timezone"),
        ("device_type", "device_type"),
        ("platform", "platform"),
    ],
)
async def test_device_context_is_cut_on_the_event_and_the_device(
    client: AsyncClient, db: AsyncSession, sample_app: App, sent: str, column: str
) -> None:
    """The devices page groups by these, and one event is stored for good."""
    body = json.dumps(
        _event(
            {"device_id": "phone", sent: "a" * 100_000},
            timestamp=datetime.now(UTC).isoformat(),
        )
    )
    answer = await client.post(
        f"/api/v1/events/{PROJECT}",
        content=zlib.compress(body.encode()),
        headers=_dsn_headers(),
    )
    assert answer.status_code == 200

    for model in (Event, Device):
        stored: str = (await db.execute(select(model.__table__.c[column]))).scalar_one()
        assert len(stored) == TEXT_VALUE_MAX_BYTES
