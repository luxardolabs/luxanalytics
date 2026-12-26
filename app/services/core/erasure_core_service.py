"""Erasure: everything held under one person's id, found and deleted on request (docs/adrs/001).

The id is a person's, so no span and no log line carries it."""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import create_service_span
from app.crud.erasure_crud import LINKED_IDS_SHOWN, erasure_crud
from app.schemas.retention_schema import PersonErased, PersonFound

logger = logging.getLogger(__name__)


class ErasureCoreService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def find(self, person: str, app_id: str | None, page: int) -> PersonFound:
        """What is held under the id, in one app or in all of them, with one page of the ids linked to
        it. Reads only."""
        with create_service_span("ErasureCoreService", "find", app_id=app_id or ""):
            events = await erasure_crud.events_by_app(self.db, person, app_id)
            linked = await erasure_crud.linked_ids(
                self.db, person, app_id, (page - 1) * LINKED_IDS_SHOWN
            )
            return PersonFound(
                events_by_app=dict(events),
                device_apps=await erasure_crud.device_apps(self.db, person, app_id),
                linked_ids=linked[:LINKED_IDS_SHOWN],
                more_linked=len(linked) > LINKED_IDS_SHOWN,
            )

    async def erase(self, person: str, app_id: str | None) -> PersonErased:
        """Delete everything held under the id, in one app or in all of them."""
        with create_service_span("ErasureCoreService", "erase", app_id=app_id or ""):
            events, devices = await erasure_crud.erase(self.db, person, app_id)
            logger.info(
                "Erased one person's data",
                extra={
                    "app_id": app_id or "all",
                    "events_deleted": events,
                    "devices_deleted": devices,
                },
            )
            return PersonErased(events=events, devices=devices)
