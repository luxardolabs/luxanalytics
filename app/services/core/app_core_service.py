"""App service — business logic for app management. Calls app_crud for DB access."""

import logging
import secrets
import string

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import create_service_span, record_exception_in_span
from app.crud.app_crud import app_crud
from app.crud.visit_crud import visit_crud
from app.models.app_model import App
from app.models.enum_model import AppKind
from app.schemas.app_schema import AppCreate, AppRow, AppStats, AppUpdate

logger = logging.getLogger(__name__)


class AppCoreService:
    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def generate_public_id(length: int = 32) -> str:
        alphabet = string.ascii_lowercase + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))

    @staticmethod
    def generate_project_id(length: int = 16) -> str:
        return "".join(secrets.choice(string.digits) for _ in range(length))

    async def create_app(self, app_data: AppCreate) -> AppRow | None:
        """Insert the app; None when the app_id is taken. A deleted app keeps its app_id for good
        (owner ruling: its events stay its own): the database's key covers live rows only (live_unique), so
        a row holding the id, deleted or not, refuses the create first; between two concurrent
        creates of a free id the database decides, so they cannot both win."""
        with create_service_span("AppCoreService", "create_app"):
            if await app_crud.exists_by_app_id(self.db, app_data.app_id):
                return None
            app = App(
                public_id=self.generate_public_id(),
                project_id=self.generate_project_id(),
                app_id=app_data.app_id,
                name=app_data.name,
                organization=app_data.organization,
                description=app_data.description,
                kind=app_data.kind,
                allowed_hosts=app_data.allowed_hosts,
                retention_days=app_data.retention_days,
                app_metadata=app_data.app_metadata,
            )
            try:
                created = await app_crud.create(self.db, app)
            except IntegrityError as exc:
                record_exception_in_span(exc)
                # Whichever unique constraint refused the insert, the app_id decides: if a row
                # holds it, this create lost to that row; otherwise the refusal was another one.
                if not await app_crud.exists_by_app_id(self.db, app_data.app_id):
                    raise
                return None
            if created.kind == AppKind.WEB:
                # An HMAC key takes events before any app holds its id.
                await self.rebuild_visits(created.app_id)
            return AppRow.model_validate(created)

    async def website_keys(self) -> list[tuple[str, str]]:
        """(project_id, public_id) of every active website."""
        with create_service_span("AppCoreService", "website_keys"):
            return await app_crud.website_keys(self.db)

    async def website_ids(self) -> list[str]:
        """Every website's app_id, deleted ones too."""
        with create_service_span("AppCoreService", "website_ids"):
            return await app_crud.website_ids(self.db)

    async def rebuild_visits(self, app_id: str) -> None:
        with create_service_span("AppCoreService", "rebuild_visits", app_id=app_id):
            await visit_crud.rebuild(self.db, app_id)

    async def get_app_by_public_id(self, public_id: str) -> App | None:
        with create_service_span("AppCoreService", "get_app_by_public_id"):
            return await app_crud.get_by_public_id(self.db, public_id)

    async def get_app_by_project_id(self, project_id: str) -> App | None:
        with create_service_span("AppCoreService", "get_app_by_project_id"):
            return await app_crud.get_by_project_id(self.db, project_id)

    async def get_app_by_app_id(self, app_id: str) -> AppRow | None:
        with create_service_span("AppCoreService", "get_app_by_app_id", app_id=app_id):
            app = await app_crud.get_by_app_id(self.db, app_id)
            return AppRow.model_validate(app) if app is not None else None

    async def get_app_by_app_id_including_deleted(self, app_id: str) -> AppRow | None:
        """The app holding this app_id even when deleted: a deleted app keeps its app_id, so the id
        cannot be registered again and its events never pass to another app."""
        with create_service_span(
            "AppCoreService", "get_app_by_app_id_including_deleted", app_id=app_id
        ):
            app = await app_crud.get_by_app_id_including_deleted(self.db, app_id)
            return AppRow.model_validate(app) if app is not None else None

    async def kind_of(self, app_id: str) -> AppKind | None:
        with create_service_span("AppCoreService", "kind_of", app_id=app_id):
            return await app_crud.kind_of(self.db, app_id)

    async def takes_events(self, app_id: str) -> bool:
        """Whether HMAC ingest takes this key's events (verify_hmac_ingest): a key with no app row
        does, an Inactive or deleted app does not."""
        with create_service_span("AppCoreService", "takes_events", app_id=app_id):
            app = await self.get_app_by_app_id_including_deleted(app_id)
            return app is None or (app.is_active and app.deleted_at is None)

    async def get_all_apps(self, include_inactive: bool = False) -> list[AppRow]:
        with create_service_span("AppCoreService", "get_all_apps"):
            apps = await app_crud.get_all(self.db, include_inactive)
            return [AppRow.model_validate(a) for a in apps]

    async def update_app(self, app_id: str, app_update: AppUpdate) -> AppRow | None:
        with create_service_span("AppCoreService", "update_app", app_id=app_id):
            app = await app_crud.get_by_app_id(self.db, app_id)
            if not app:
                return None
            for field, value in app_update.model_dump(exclude_unset=True).items():
                setattr(app, field, value)
            return AppRow.model_validate(await app_crud.update(self.db, app))

    async def replace_website_key(self, app_id: str) -> AppRow | None:
        """Give the website a new key; the one before it is refused from then on. None when no website
        has this app_id: a mobile app's key is inside its released builds, and a new one would
        silence every install."""
        with create_service_span(
            "AppCoreService", "replace_website_key", app_id=app_id
        ):
            app = await app_crud.get_by_app_id(self.db, app_id)
            if app is None or app.kind != AppKind.WEB:
                return None
            app.public_id = self.generate_public_id()
            replaced = AppRow.model_validate(await app_crud.update(self.db, app))
            logger.info("Website DSN replaced", extra={"app_id": app_id})
            return replaced

    async def delete_app(self, app_id: str) -> bool:
        with create_service_span("AppCoreService", "delete_app", app_id=app_id):
            app = await app_crud.get_by_app_id(self.db, app_id)
            if not app:
                return False
            await app_crud.soft_delete(self.db, app)
            return True

    async def restore_app(self, app_id: str) -> AppRow | None:
        """Bring a deleted app back, active; None when no app holds this app_id."""
        with create_service_span("AppCoreService", "restore_app", app_id=app_id):
            app = await app_crud.get_by_app_id_including_deleted(self.db, app_id)
            if app is None:
                return None
            return AppRow.model_validate(await app_crud.restore(self.db, app))

    async def search_apps(self, query: str) -> list[AppRow]:
        with create_service_span("AppCoreService", "search_apps"):
            if not query:
                apps = await app_crud.get_all(self.db, include_inactive=True)
            else:
                apps = await app_crud.search(self.db, query)
            return [AppRow.model_validate(a) for a in apps]

    async def get_event_counts(self, app_ids: list[str]) -> dict[str, int]:
        with create_service_span("AppCoreService", "get_event_counts"):
            return await app_crud.event_counts(self.db, app_ids)

    async def get_app_stats(self, app_id: str) -> AppStats:
        with create_service_span("AppCoreService", "get_app_stats", app_id=app_id):
            return AppStats.model_validate(await app_crud.get_stats(self.db, app_id))
