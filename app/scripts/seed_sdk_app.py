"""Ensure the dev server has the app the Swift SDK's integration tests send to (LUXANALYTI-73).

Idempotent and dev-only: run `make seed-sdk-app`. It creates `sdk-integration` when it is missing,
reactivates it when it was deactivated, and prints its DSN on stdout, for the owner to store as a
LuxPM credential. Never logged, never committed.
"""

import asyncio
import sys
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.database import get_db_context
from app.schemas.app_schema import AppCreate, AppRow, AppUpdate
from app.services.core.app_core_service import AppCoreService

SDK_APP_ID = "sdk-integration"


class NotADevEnvironment(RuntimeError):
    """The seed was asked to run outside dev/test."""


async def ensure_sdk_app(db: AsyncSession) -> AppRow:
    """The `sdk-integration` app, created, restored or reactivated as needed; ids stable across runs."""
    # A test app must never be minted on prod.
    if settings.is_production:
        raise NotADevEnvironment(
            f"refusing to seed {SDK_APP_ID!r} in ENVIRONMENT={settings.ENVIRONMENT!r}"
        )
    core = AppCoreService(db)
    app = await core.get_app_by_app_id_including_deleted(SDK_APP_ID)
    if app is None:
        # None: another seed run created it first, and the read below finds it.
        await core.create_app(
            AppCreate(
                app_id=SDK_APP_ID,
                name="SDK integration tests",
                organization="Luxardo Labs",
                description="Swift SDK integration tests against dev; disposable data.",
            )
        )
        app = await core.get_app_by_app_id_including_deleted(SDK_APP_ID)
    if app is None:
        raise LookupError(f"{SDK_APP_ID!r} was neither found nor created")
    if app.deleted_at is not None:
        restored = await core.restore_app(SDK_APP_ID)
        if restored is not None:
            return restored
    if not app.is_active:
        updated = await core.update_app(SDK_APP_ID, AppUpdate(is_active=True))
        if updated is not None:
            return updated
    return app


def makes_a_dsn(external_url: str) -> bool:
    """Whether a DSN can be built on this base URL: http(s), a host, a real port if any, and no user
    info (the DSN puts the app's public id there)."""
    try:
        base = urlsplit(external_url)
        _ = base.port  # raises ValueError when it is no port number
    except ValueError:
        return False
    return (
        base.scheme in ("http", "https")
        and bool(base.hostname)
        and "@" not in base.netloc
        and not any(c.isspace() for c in external_url)
    )


def dsn_for(app: AppRow, external_url: str) -> str:
    """https://PUBLIC_ID@host[:port]/api/v1/events/PROJECT_ID on the public base URL."""
    base = urlsplit(external_url)
    return (
        f"{base.scheme}://{app.public_id}@{base.netloc}/api/v1/events/{app.project_id}"
    )


async def main() -> int:
    external_url = settings.EXTERNAL_URL or ""
    if not makes_a_dsn(external_url):
        sys.stderr.write(
            "EXTERNAL_URL must be an http(s) URL with a host; the DSN is built from it\n"
        )
        return 2
    try:
        async with get_db_context() as db:
            app = await ensure_sdk_app(db)
    except NotADevEnvironment as e:
        sys.stderr.write(f"{e}\n")
        return 2
    sys.stdout.write(dsn_for(app, external_url) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
