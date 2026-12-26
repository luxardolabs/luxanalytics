"""DataViewService: the Data page, where the operator sees what retention will delete, downloads the
stored daily totals, and erases one person's data (docs/adrs/001)."""

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.telemetry import create_service_span, record_exception_in_span
from app.schemas.app_schema import RetentionDays
from app.schemas.retention_schema import PersonFound
from app.services.core.erasure_core_service import ErasureCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.views.apps_view_service import retention_text
from app.web.templates import templates

_DAYS: TypeAdapter[int | None] = TypeAdapter(RetentionDays)


def _held(found: PersonFound) -> bool:
    return bool(found.events_by_app or found.device_apps)


class DataViewService:
    def __init__(self, db: AsyncSession, request: Request) -> None:
        self._retention = RetentionCoreService(db)
        self._erasure = ErasureCoreService(db)
        self._request = request

    def _url(self, route: str) -> str:
        return str(self._request.app.url_path_for(route))

    async def page_context(self) -> dict[str, Any]:
        with create_service_span("DataViewService", "page_context"):
            lines = await self._retention.report(settings.EVENT_RETENTION_DAYS)
            return {
                "urls": {
                    "report": self._url("data.report"),
                    "find": self._url("data.find"),
                    "totals": self._url("data.totals"),
                },
                "server_setting": retention_text(settings.EVENT_RETENTION_DAYS),
                "app_options": [
                    {"value": "", "label": "All apps"},
                    *(
                        {"value": line.app_id, "label": line.name or line.app_id}
                        for line in lines
                    ),
                ],
            }

    async def report(self, days: str | None) -> Response:
        """The report under the server's setting, or under the number of days being tried."""
        with create_service_span("DataViewService", "report"):
            server = settings.EVENT_RETENTION_DAYS
            error = None
            if days is not None and days.strip():
                try:
                    server = _DAYS.validate_python(days) or None
                except ValidationError as e:
                    record_exception_in_span(e)
                    error = "Days must be 0 (keep for ever) or a whole number from 30 to 36500"
            lines = await self._retention.report(server)
            response = templates.TemplateResponse(
                self._request,
                "partials/data/report.html",
                {
                    "error": error,
                    "tried": server != settings.EVENT_RETENTION_DAYS,
                    "setting": retention_text(server),
                    "total_past": sum(line.past_retention for line in lines),
                    "lines": [
                        {
                            **line.model_dump(),
                            "retention": retention_text(line.days),
                            "source": "its own" if line.own_setting else "the server's",
                        }
                        for line in lines
                    ],
                },
                status_code=400 if error else 200,
            )
            if error:
                # Swapped into the report, with the server's own under it: the form's request took the
                # place of any report still loading.
                response.headers["HX-Error-Swap"] = "true"
            return response

    async def find(self, person: str, app_id: str, page: int) -> Response:
        """What is held under the id, with the button that erases it. An id copied with a space around it
        is looked for without it when nothing carries it as typed."""
        with create_service_span("DataViewService", "find", app_id=app_id):
            if not person:
                return self._refused("#person-result", "Enter an id to look for")
            found = await self._erasure.find(person, app_id or None, page)
            typed, trimmed = person, person.strip()
            if trimmed not in ("", typed) and not _held(found):
                person = trimmed
                found = await self._erasure.find(person, app_id or None, page)
            return templates.TemplateResponse(
                self._request,
                "partials/data/person.html",
                {
                    "person": person,
                    "app_id": app_id,
                    "events": sum(found.events_by_app.values()),
                    "events_by_app": found.events_by_app,
                    "device_apps": found.device_apps,
                    "linked_ids": found.linked_ids,
                    "next_page": page + 1 if found.more_linked else None,
                    "held": _held(found),
                    "find_url": self._url("data.find"),
                    "erase_url": self._url("data.erase"),
                },
            )

    async def erase(self, person: str, app_id: str) -> Response:
        with create_service_span("DataViewService", "erase", app_id=app_id):
            if not person:
                return self._refused("#person-result", "Enter an id to erase")
            erased = await self._erasure.erase(person, app_id or None)
            return templates.TemplateResponse(
                self._request, "partials/data/erased.html", erased.model_dump()
            )

    async def totals_json(self) -> tuple[bytes, str]:
        """Every stored day as a JSON download: (body, filename)."""
        with create_service_span("DataViewService", "totals_json"):
            totals = await self._retention.stored_totals()
            filename = f"daily_totals_{datetime.now(UTC).strftime('%Y%m%d')}.json"
            return json.dumps(totals, indent=2).encode(), filename

    def _refused(self, target: str, message: str) -> Response:
        """A 400 shown in `target` (the emitted htmx-error-swap honours HX-Error-Swap)."""
        response = templates.TemplateResponse(
            self._request,
            "partials/apps/form_error.html",
            {"message": message},
            status_code=400,
        )
        response.headers["HX-Retarget"] = target
        response.headers["HX-Error-Swap"] = "true"
        return response
