"""AppsViewService — the web seam for the apps admin surface.

Shapes form input into DTOs, calls AppCoreService, and converts what it returns into the
schemas the templates render (no ORM object reaches a template). The DSN is built here:
it is a URL, so it is assembled in the view from the ingest route's NAME
(luxarch --playbook url-in-view), never on the model.
"""

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from fastapi import HTTPException, Request, status
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.retention_days import MIN_RETENTION_DAYS, days_in_force
from app.core.telemetry import create_service_span
from app.models.enum_model import AppKind
from app.schemas.app_schema import (
    AppCreate,
    AppEditForm,
    AppListItem,
    AppResponse,
    AppRow,
    AppUpdate,
    AppUrls,
)
from app.services.core.app_core_service import AppCoreService
from app.web.templates import templates

# The ingest route a DSN points at (app/api/v1/routers/events_router.py).
_DSN_ROUTE = "api.events.create_for_project"
# The route a website's proxy sends its beacon's events to (docs/web-analytics.md).
_WEB_ROUTE = "api.v2.web.create_events"
_KIND_OPTIONS = [
    {"value": AppKind.MOBILE.value, "label": "Mobile app"},
    {"value": AppKind.WEB.value, "label": "Website"},
]


def retention_text(days: int | None) -> str:
    """A retention in force, as a person reads it."""
    return "Kept for ever" if days is None else f"Deleted after {days} days"


def _retention_help() -> str:
    server = settings.EVENT_RETENTION_DAYS
    default = "keep for ever" if server is None else f"{server} days"
    return (
        f"Blank: the server's setting ({default}). 0: keep for ever. Otherwise "
        f"{MIN_RETENTION_DAYS} or more; older events are deleted daily and cannot be brought back."
    )


def page_context(request: Request) -> dict[str, Any]:
    """The apps page: where its list and its New App panel load from."""
    path_for = request.app.url_path_for
    return {"urls": {"list": path_for("apps.list"), "new": path_for("apps.new_panel")}}


def new_panel_context(request: Request) -> dict[str, Any]:
    """The New App form: no app yet, and the route it posts to."""
    return {
        "app": None,
        "create_url": request.app.url_path_for("apps.create"),
        "kind_options": _KIND_OPTIONS,
        "retention_help": _retention_help(),
    }


_FORM_MEDIA_TYPES = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data"}
)


def form_body(request: Request) -> None:
    """The edit route's dependency: it reads a form only. Any other body (JSON, plain text, none)
    would parse as a form of no fields and change nothing behind a 200, so it is a 415."""
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() not in _FORM_MEDIA_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "The edit takes a form body"
        )


class AppFormError(ValueError):
    """The app form was refused; the message is what the form's error box shows."""


class DuplicateAppIdError(AppFormError):
    """An app with this app_id already exists."""


def _form_message(error: ValidationError) -> str:
    """The refused fields and why, without echoing the submitted values."""
    return "; ".join(
        f"{'.'.join(str(part) for part in e['loc'])}: {e['msg']}"
        for e in error.errors(include_input=False)
    )


def _create_form(
    name: str,
    app_id: str,
    organization: str | None,
    description: str | None,
    kind: str,
    allowed_hosts: str,
    retention_days: str,
) -> AppCreate:
    """The New App form as a validated DTO; AppFormError names what the form got wrong."""
    try:
        return AppCreate.model_validate(
            {
                "name": name,
                "app_id": app_id,
                "organization": organization,
                "description": description,
                "kind": kind,
                "allowed_hosts": allowed_hosts,
                "retention_days": retention_days,
            }
        )
    except ValidationError as exc:
        raise AppFormError(_form_message(exc)) from exc


def _update_form(form: AppEditForm) -> AppUpdate:
    """The edit form as a validated DTO, built in one call: a field the form did not send stays
    unset (unchanged), an optional text field it sent blank is cleared, and an empty name is
    refused; AppFormError names what the form got wrong.

    The Active toggle is a checkbox, which a browser OMITS when unchecked: on the browser's form,
    which always sends the name, a missing is_active means False. A request without the name is
    not that form, and leaves is_active as it is: inactive is the ingest kill switch. A form with
    none of the fields is refused: it would change nothing behind a success."""
    if all(
        value is None
        for value in (
            form.name,
            form.organization,
            form.description,
            form.allowed_hosts,
            form.retention_days,
            form.is_active,
        )
    ):
        raise AppFormError(
            "The form sent none of name, organization, description, allowed_hosts, "
            "retention_days or is_active"
        )
    fields: dict[str, str | bool | None] = {}
    if form.is_active is not None:
        fields["is_active"] = form.is_active
    elif form.name is not None:
        fields["is_active"] = False
    if form.name is not None:
        fields["name"] = form.name
    for field, value in (
        ("organization", form.organization),
        ("description", form.description),
    ):
        if value is not None:
            fields[field] = value or None
    if form.allowed_hosts is not None:
        fields["allowed_hosts"] = form.allowed_hosts
    if form.retention_days is not None:
        fields["retention_days"] = form.retention_days
    try:
        return AppUpdate.model_validate(fields)
    except ValidationError as exc:
        raise AppFormError(_form_message(exc)) from exc


class AppsViewService:
    def __init__(self, db: AsyncSession, request: Request) -> None:
        self._core = AppCoreService(db)
        self._request = request

    def _dsn(self, app: AppRow) -> str:
        """https://PUBLIC_ID@ and the address the app's events are posted to, on the public base URL."""
        route = _WEB_ROUTE if app.kind == AppKind.WEB else _DSN_ROUTE
        path = self._request.app.url_path_for(route, project_id=app.project_id)
        base = urlsplit(settings.EXTERNAL_URL or str(self._request.base_url))
        return f"{base.scheme}://{app.public_id}@{base.netloc}{path}"

    def _urls(self, app_id: str) -> AppUrls:
        """Paths resolved by route NAME (luxarch --playbook url-in-view). Paths, not absolute URLs:
        behind the proxy the request's scheme can read http, and an http:// link in an https page
        is blocked as mixed content."""
        path_for = self._request.app.url_path_for
        dashboard = path_for("dashboard.overview.page")
        # The app routes take {app_id:appid}, which the server fills from the decoded path, so a "/"
        # travels as %2F: a literal "/" would let a browser resolve a ".." id segment away and send
        # the request to another app.
        encoded = quote(app_id, safe="")
        return AppUrls(
            detail=path_for("apps.detail_panel", app_id=encoded),
            edit=path_for("apps.edit_panel", app_id=encoded),
            update=path_for("apps.update", app_id=encoded),
            new_dsn=path_for("apps.new_dsn", app_id=encoded),
            dashboard=f"{dashboard}?{urlencode({'app_id': app_id})}",
        )

    def _response(self, app: AppRow) -> AppResponse:
        return AppResponse(
            **app.model_dump(),
            dsn=self._dsn(app),
            is_website=app.kind == AppKind.WEB,
            hosts_text=", ".join(app.allowed_hosts),
            retention_value=""
            if app.retention_days is None
            else str(app.retention_days),
            retention_text=retention_text(
                days_in_force(app.retention_days, settings.EVENT_RETENTION_DAYS)
            ),
            beacon_endpoint=str(
                self._request.app.url_path_for(_WEB_ROUTE, project_id=app.project_id)
            ),
            urls=self._urls(app.app_id),
        )

    async def _get(self, app_id: str) -> AppRow:
        with create_service_span("AppsViewService", "_get", app_id=app_id):
            app = await self._core.get_app_by_app_id(app_id)
            if app is None:
                raise HTTPException(404, "App not found")
            return app

    async def list_context(self, q: str = "") -> dict[str, Any]:
        """The apps list partial: every app (inactive included) with its event count."""
        with create_service_span("AppsViewService", "list_context"):
            apps = (
                await self._core.search_apps(q)
                if q
                else await self._core.get_all_apps(include_inactive=True)
            )
            counts = await self._core.get_event_counts([a.app_id for a in apps])
            items = []
            for app in apps:
                items.append(
                    AppListItem(
                        app_id=app.app_id,
                        name=app.name,
                        organization=app.organization,
                        is_active=app.is_active,
                        public_id=app.public_id,
                        dsn=self._dsn(app),
                        event_count=counts.get(app.app_id, 0),
                        urls=self._urls(app.app_id),
                    )
                )
            return {"apps": items}

    async def edit_panel_context(self, app_id: str) -> dict[str, Any]:
        with create_service_span(
            "AppsViewService", "edit_panel_context", app_id=app_id
        ):
            return {
                "app": self._response(await self._get(app_id)),
                "retention_help": _retention_help(),
            }

    async def detail_panel_context(self, app_id: str) -> dict[str, Any]:
        with create_service_span(
            "AppsViewService", "detail_panel_context", app_id=app_id
        ):
            app = await self._get(app_id)
            stats = await self._core.get_app_stats(app_id)
            return {"app": self._response(app), "stats": stats}

    async def create(
        self,
        name: str,
        app_id: str,
        organization: str | None,
        description: str | None,
        kind: str,
        allowed_hosts: str,
        retention_days: str,
    ) -> str:
        """Create the app; returns the toast message. Raises AppFormError (DuplicateAppIdError
        when the app_id is taken)."""
        with create_service_span("AppsViewService", "create", app_id=app_id):
            data = _create_form(
                name,
                app_id,
                organization,
                description,
                kind,
                allowed_hosts,
                retention_days,
            )
            app = await self._core.create_app(data)
            if app is None:
                held = await self._core.get_app_by_app_id_including_deleted(app_id)
                if held is not None and held.deleted_at is not None:
                    raise DuplicateAppIdError(
                        f'App ID "{app_id}" belongs to a deleted app and cannot be reused'
                    )
                raise DuplicateAppIdError(f'App ID "{app_id}" already exists')
            return f"App '{app.name}' created"

    async def update(
        self,
        app_id: str,
        form: AppEditForm,
    ) -> str:
        """Apply the edit form (see `_update_form` for the Active toggle); returns the toast
        message. Raises AppFormError."""
        with create_service_span("AppsViewService", "update", app_id=app_id):
            update = _update_form(form)
            app = await self._core.update_app(app_id, update)
            if app is None:
                raise HTTPException(404, "App not found")
            return f"App '{app.name}' updated"

    async def new_dsn(self, app_id: str) -> Response:
        """Replace a website's DSN; its panel again, with the new one."""
        with create_service_span("AppsViewService", "new_dsn", app_id=app_id):
            app = await self._core.replace_website_key(app_id)
            if app is None:
                raise HTTPException(404, "Website not found")
            response = templates.TemplateResponse(
                self._request,
                "partials/apps/detail_panel.html",
                await self.detail_panel_context(app_id),
            )
            toast = {
                "message": f"New DSN for '{app.name}': copy it to the site's settings",
                "type": "success",
            }
            response.headers["HX-Trigger"] = json.dumps({"showtoast": toast})
            return response

    async def delete(self, app_id: str) -> str:
        """Delete the app; returns the toast message."""
        with create_service_span("AppsViewService", "delete", app_id=app_id):
            app = await self._get(app_id)
            await self._core.delete_app(app_id)
            return f"App '{app.name}' deleted"

    async def list_with_toast(self, message: str) -> Response:
        """After a create/update/delete: the refreshed list, retargeted into #apps-list, toasted,
        and the panel the form is in closed.
        The form sends the search box along (hx-include), so the list stays what the box says."""
        with create_service_span("AppsViewService", "list_with_toast"):
            q = (await self._request.form()).get("q")
            typed = q if isinstance(q, str) and "\x00" not in q else ""
            response = templates.TemplateResponse(
                self._request, "partials/apps/list.html", await self.list_context(typed)
            )
            response.headers["HX-Trigger"] = json.dumps(
                {
                    "showtoast": {"message": message, "type": "success"},
                    "closepanel": True,
                }
            )
            response.headers["HX-Retarget"] = "#apps-list"
            return response

    def form_error(self, message: str) -> Response:
        """A 400 shown in the form's own error box (the emitted htmx-error-swap honours
        HX-Error-Swap), not swapped over the apps list the form targets."""
        with create_service_span("AppsViewService", "form_error"):
            response = templates.TemplateResponse(
                self._request,
                "partials/apps/form_error.html",
                {"message": message},
                status_code=400,
            )
            response.headers["HX-Retarget"] = "#form-errors"
            response.headers["HX-Error-Swap"] = "true"
            return response

    async def export_json(self) -> tuple[bytes, str]:
        """Every app as a JSON download: (body, filename)."""
        with create_service_span("AppsViewService", "export_json"):
            apps = [
                self._response(a)
                for a in await self._core.get_all_apps(include_inactive=True)
            ]
            data = [
                {
                    "app_id": a.app_id,
                    "name": a.name,
                    "organization": a.organization,
                    "kind": a.kind.value,
                    "allowed_hosts": a.allowed_hosts,
                    "retention_days": a.retention_days,
                    "public_id": a.public_id,
                    "dsn": a.dsn,
                    "is_active": a.is_active,
                    "created_at": a.created_at.isoformat(),
                    "updated_at": a.updated_at.isoformat(),
                }
                for a in apps
            ]
            filename = f"apps_{datetime.now(UTC).strftime('%Y%m%d')}.json"
            return json.dumps(data, indent=2).encode(), filename
