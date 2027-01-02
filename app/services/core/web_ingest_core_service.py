"""Web ingest: a beacon batch becomes ordinary events, stored by EventCoreService."""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import SCREEN_SHOWN, SCRIPT_FAILED, VISITOR_NOT_KEPT
from app.core.geoip import Location, locate
from app.core.telemetry import create_service_span
from app.core.user_agent import Browser, browser_from
from app.schemas.web_event_schema import WebEvent, WebEventBatch
from app.services.core.event_core_service import EventCoreService

logger = logging.getLogger(__name__)

# A page view carries the name and key a mobile screen view does, so journeys read both.
_EVENT_NAMES = {
    "view": "screen_viewed",
    "leave": "page_left",
    "link": "link_clicked",
    "download": "file_downloaded",
    "form": "form_submitted",
    "action": "action_performed",
    "rage_click": "rage_clicked",
    "error": SCRIPT_FAILED,
    "shown": SCREEN_SHOWN,
}
_NOT_PROPERTIES = {"id", "type", "timestamp", "path"}


def _metadata(
    batch: WebEventBatch,
    event: WebEvent,
    host: str,
    browser: Browser,
    location: Location,
) -> dict[str, str]:
    """The event's metadata as the ingest takes it: string to string, a value not known left out."""
    values = {
        "platform": "web",
        "device_id": batch.visitor_id,
        VISITOR_NOT_KEPT: None if batch.visitor_kept else "true",
        "device_type": browser.device_type,
        "system_version": " ".join(
            part for part in (browser.os, browser.os_version) if part
        ),
        "screen_resolution": batch.screen_resolution,
        "locale": batch.locale,
        "timezone": batch.timezone,
        "host": host,
        "screen": event.path,
        "beacon_version": batch.beacon_version,
        "browser": browser.name,
        "browser_version": browser.version,
        "os": browser.os,
        **location._asdict(),
        **event.model_dump(exclude=_NOT_PROPERTIES),
    }
    return {key: str(value) for key, value in values.items() if value not in (None, "")}


class WebIngestCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self._events = EventCoreService(db)

    async def ingest(
        self,
        app_id: str,
        batch: WebEventBatch,
        host: str,
        user_agent: str,
        client_ip: str,
    ) -> int:
        """Store the batch, sent by a page on `host`, and return how many events were new. A crawler's or a script's batch is
        dropped, which its sender is not told. The address is read for the location and the ingest
        limits, and is not stored."""
        with create_service_span("WebIngestCoreService", "ingest", app_id=app_id):
            browser = browser_from(user_agent)
            if browser is None:
                logger.info(
                    "Web batch dropped: not a person's browser",
                    extra={"app_id": app_id, "events_count": len(batch.events)},
                )
                return 0
            location = locate(client_ip)
            payload = [
                {
                    "id": event.id,
                    "name": _EVENT_NAMES[event.type],
                    "timestamp": event.timestamp,
                    # A screen visits nothing, so it is in no visit.
                    "session_id": None if event.type == "shown" else batch.session_id,
                    "metadata": _metadata(batch, event, host, browser, location),
                }
                for event in batch.events
            ]
            result = await self._events.ingest(app_id, payload, client_ip)
            return result.stored
