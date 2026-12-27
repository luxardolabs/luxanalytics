"""Event ingest service — business logic for event creation. Calls CRUD for DB access."""

import logging
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import Field, TypeAdapter
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MAX_BATCH_EVENTS
from app.core.constants import DEVICE_CONTEXT_KEYS
from app.core.rate_limiter import enforce_ingest_limits, refund
from app.core.telemetry import create_service_span, record_exception_in_span
from app.crud.app_crud import app_crud
from app.crud.device_crud import device_crud
from app.crud.event_crud import EventWriteCRUD, event_crud
from app.crud.visit_crud import visit_crud
from app.models.enum_model import AppKind
from app.models.event_model import Event
from app.schemas.event_schema import (
    BatchEventRequest,
    EventCreate,
    IngestResult,
)

logger = logging.getLogger(__name__)

event_write_crud = EventWriteCRUD()

# GET /stats counts the last year of events.
STATS_WINDOW_HOURS = 8760

# The bare-list form carries the same cap as {"events": [...]} (BatchEventRequest).
_EVENT_LIST: TypeAdapter[list[EventCreate]] = TypeAdapter(
    Annotated[list[EventCreate], Field(min_length=1, max_length=MAX_BATCH_EVENTS)]
)


class InvalidEventPayload(ValueError):
    """The decoded body is neither one event, {"events": [...]}, nor a list of events."""


class TooManyMetadataEntries(ValueError):
    """The request's events carry more metadata entries than one request may."""


# Validation costs time and memory for every metadata entry, and a refused request spends none of
# the ingest budget, so the entries are counted first. A full batch may carry 50 in each event.
MAX_REQUEST_METADATA_ENTRIES = 50 * MAX_BATCH_EVENTS


def _refuse_too_many_entries(payload: object) -> None:
    """TooManyMetadataEntries when the decoded body's events hold more metadata entries than
    MAX_REQUEST_METADATA_ENTRIES. A shape it does not know is left to the validation."""
    events = payload.get("events", [payload]) if isinstance(payload, dict) else payload
    if not isinstance(events, list):
        return
    entries = 0
    for event in events:
        metadata = event.get("metadata") if isinstance(event, dict) else None
        if isinstance(metadata, dict):
            entries += len(metadata)
    if entries > MAX_REQUEST_METADATA_ENTRIES:
        raise TooManyMetadataEntries(
            f"Too many metadata entries: at most {MAX_REQUEST_METADATA_ENTRIES} in one request"
        )


def events_from_payload(payload: object) -> list[EventCreate]:
    """The three accepted ingest shapes, validated. Raises TooManyMetadataEntries, or
    pydantic.ValidationError on a bad event."""
    _refuse_too_many_entries(payload)
    if isinstance(payload, dict):
        if "events" in payload:
            return BatchEventRequest.model_validate(payload).events
        return [EventCreate.model_validate(payload)]
    if isinstance(payload, list):
        return _EVENT_LIST.validate_python(payload)
    raise InvalidEventPayload(
        'payload must be an event object, {"events": [...]}, or a list of events'
    )


def _events_per_device(events: list[EventCreate]) -> Counter[str | None]:
    """Each device's events in a batch, a repeated client_event_id counted once: the batch stores
    it once (create_events dedupes on it), so a copy must not cost the device's budget. A copy
    already stored by an earlier batch is still counted: knowing that takes the write the limit
    is there to spare."""
    seen: set[str] = set()
    counts: Counter[str | None] = Counter()
    for event in events:
        if event.client_event_id is not None:
            if event.client_event_id in seen:
                continue
            seen.add(event.client_event_id)
        counts[event.metadata.get("device_id")] += 1
    return counts


def _latest_device_row(
    rows: list[tuple[datetime, str, dict[str, Any]]],
) -> dict[str, Any]:
    """One device's upsert from a batch: its events (event time, event id, row) in time order,
    each later event's keys over the earlier ones. An offline queue flushes oldest first, so the
    first event is the stalest; a key no event sent stays None (the upsert then keeps the stored
    value), and a value sent empty is one not sent. Equal event times are ordered by event id, as the profile's device rows order them
    (event_crud `_latest_sent`), so both pick the same event."""
    ordered = sorted(rows, key=lambda row: (row[0], row[1]))
    merged: dict[str, Any] = dict.fromkeys(ordered[0][2])
    for _, _, row in ordered:
        merged.update({k: v for k, v in row.items() if v is not None and v != ""})
    return merged


class WebsiteBusy(Exception):
    """The website's rows are being written again or a person is being erased: nothing was stored, and
    a retry in a moment can succeed."""


def _waited_too_long(error: DBAPIError) -> bool:
    """PostgreSQL gave up a wait for a lock (lock_not_available)."""
    return getattr(error.orig, "sqlstate", None) == "55P03"


def _connection_failed(error: Exception) -> bool:
    """The database could not be reached or the connection broke: nothing of the batch was stored
    and a retry can succeed. A failure caused by the batch's own data is not one."""
    return isinstance(error, OperationalError | InterfaceError) or (
        isinstance(error, DBAPIError) and error.connection_invalidated
    )


class EventCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def ingest(
        self, app_id: str, payload: object, client_ip: str
    ) -> IngestResult:
        """Validate a decoded ingest payload, hold it to the ingest limits and store its events
        (see events_from_payload). AppRateLimitExceeded when the client address, a device or the
        app is over its limit; WebsiteBusy when a website's lock is not to be had. A connection failure during the insert gives the batch's limits back; any
        other failure does not (a client could make its own batches fail), and neither does a failure
        at commit, which the request's session owner runs after this returns."""
        with create_service_span("EventCoreService", "ingest", app_id=app_id):
            events = events_from_payload(payload)
            spent = await enforce_ingest_limits(
                app_id, client_ip, _events_per_device(events)
            )
            logger.debug(
                "Analytics payload received",
                extra={
                    "app_id": app_id,
                    "batch_size": len(events),
                    "event_names": [e.name for e in events],
                },
            )
            try:
                created = await self.create_events(app_id, events)
            except Exception as e:
                record_exception_in_span(e)
                # Not given back, or one address could keep posts waiting without end.
                if isinstance(e, DBAPIError) and _waited_too_long(e):
                    raise WebsiteBusy("The website is busy, try again shortly") from e
                if _connection_failed(e):
                    await refund(spent)
                raise
            logger.info(
                "Analytics events processed",
                extra={
                    "app_id": app_id,
                    "events_count": len(created),
                    "duplicates": len(events) - len(created),
                    "event_types": sorted({e.name for e in created}),
                    "batch_type": "batch" if len(events) > 1 else "single",
                },
            )
            return IngestResult(received=len(events), stored=len(created))

    async def count_events(self, app_id: str, hours: int = STATS_WINDOW_HOURS) -> int:
        """Events the app sent in the last `hours`."""
        with create_service_span("EventCoreService", "count_events", app_id=app_id):
            conditions = event_crud.time_conditions(hours=hours, app_id=app_id)
            return await event_crud.count(self.db, conditions)

    async def _shares_a_website(self, app_id: str) -> bool:
        """Whether the events are a website's, whose lock is then held with the other posts. An HMAC
        key sends before any app holds its id: the lock waits for one being registered, whose visits
        are made without the events of this request, and keeps the next one waiting for them."""
        with create_service_span(
            "EventCoreService", "_shares_a_website", app_id=app_id
        ):
            kind = await app_crud.kind_of(self.db, app_id)
            if kind == AppKind.MOBILE:
                return False
            await visit_crud.share(self.db, app_id)
            if kind is None:
                kind = await app_crud.kind_of(self.db, app_id)
            return kind == AppKind.WEB

    async def create_events(
        self, app_id: str, events: list[EventCreate]
    ) -> list[Event]:
        """Store events with promoted columns, properties JSONB, and device upserts. Returns the
        events newly stored: one whose client id this app already sent, or that repeats earlier
        in the same batch, is acknowledged and skipped (LUXANALYTI-68)."""
        with create_service_span("EventCoreService", "create_events", app_id=app_id):
            is_website = await self._shares_a_website(app_id)
            received_at = datetime.now(UTC)
            insert_data = []
            # Each device's rows from this batch, with their event times (merged below).
            device_rows: dict[str, list[tuple[datetime, str, dict[str, Any]]]] = {}

            seen_client_ids: set[str] = set()
            for event_data in events:
                client_id = event_data.client_event_id
                if client_id is not None:
                    # One INSERT cannot touch the same conflict key twice: drop repeats first.
                    if client_id in seen_client_ids:
                        continue
                    seen_client_ids.add(client_id)
                # Ascending in the batch's order: the SDK's times are whole seconds, and the id is
                # what orders the events of one second.
                event_id = str(uuid.uuid7())
                metadata = event_data.metadata or {}

                device_id = metadata.get("device_id")
                device_model = metadata.get("device_model")
                os_version = metadata.get("system_version")
                app_version = metadata.get("app_version")
                platform = metadata.get("platform", "ios")

                properties = {
                    k: v for k, v in metadata.items() if k not in DEVICE_CONTEXT_KEYS
                }

                insert_data.append(
                    {
                        "id": event_id,
                        "client_event_id": client_id,
                        "app_id": app_id,
                        "name": event_data.name,
                        "timestamp": event_data.timestamp,
                        "user_id": event_data.user_id,
                        "session_id": event_data.session_id,
                        "device_id": device_id,
                        "device_model": device_model,
                        "os_version": os_version,
                        "app_version": app_version,
                        "platform": platform,
                        "device_type": metadata.get("device_type"),
                        "build_number": metadata.get("build_number"),
                        "screen_resolution": metadata.get("screen_resolution"),
                        "locale": metadata.get("locale"),
                        "timezone": metadata.get("timezone"),
                        "is_testflight": metadata["is_testflight"] == "true"
                        if "is_testflight" in metadata
                        else None,
                        "properties": properties or None,
                        "received_at": received_at,
                    }
                )

                if device_id:
                    device_rows.setdefault(device_id, []).append(
                        (
                            event_data.timestamp,
                            event_id,
                            {
                                "device_id": device_id,
                                "app_id": app_id,
                                "device_model": device_model,
                                "device_type": metadata.get("device_type"),
                                "os_version": os_version,
                                "app_version": app_version,
                                "build_number": metadata.get("build_number"),
                                "screen_resolution": metadata.get("screen_resolution"),
                                "locale": metadata.get("locale"),
                                "timezone": metadata.get("timezone"),
                                "is_testflight": metadata["is_testflight"] == "true"
                                if "is_testflight" in metadata
                                else None,
                                # None when not sent: only the event row takes the default
                                "platform": metadata.get("platform"),
                                "first_seen": received_at,
                                "last_seen": received_at,
                            },
                        )
                    )

            # One key order for every request: two concurrent requests carrying the same client
            # ids (or devices) in different orders would otherwise deadlock on the unique index.
            insert_data.sort(key=lambda row: str(row["client_event_id"] or ""))
            inserted = await event_write_crud.bulk_insert(self.db, insert_data)

            # Only stored events refresh a device: a resent batch is older than what came after it.
            for device_id in sorted(device_rows):
                stored = [row for row in device_rows[device_id] if row[1] in inserted]
                if stored:
                    await device_crud.upsert(self.db, _latest_device_row(stored))

            if inserted and is_website:
                await visit_crud.merge(
                    self.db, app_id, [uuid.UUID(event_id) for event_id in inserted]
                )

            return [Event(**data) for data in insert_data if data["id"] in inserted]
