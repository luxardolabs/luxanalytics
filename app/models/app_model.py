from typing import Any

from sqlalchemy import Boolean, Enum, Integer, String, Text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.soft_delete import live_unique
from app.models.base_model import UUIDBaseModel
from app.models.enum_model import AppKind


class App(UUIDBaseModel):
    """Application registration for multi-tenant event collection. Soft-deleted (the emitted
    SoftDeleteMixin, through UUIDBaseModel): its keys are unique over live rows (live_unique). A
    deleted app still keeps its app_id for good: AppCoreService.create_app refuses an id any row
    holds (owner ruling: its events stay its own)."""

    __tablename__ = "apps"
    __table_args__ = (
        live_unique("uq_apps_public_id", "public_id"),
        live_unique("uq_apps_project_id", "project_id"),
        live_unique("uq_apps_app_id", "app_id"),
    )

    public_id: Mapped[str] = mapped_column(String(32), nullable=False)
    project_id: Mapped[str] = mapped_column(String(16), nullable=False)
    app_id: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    organization: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)

    kind: Mapped[AppKind] = mapped_column(
        Enum(
            AppKind,
            native_enum=False,
            values_callable=lambda kinds: [kind.value for kind in kinds],
            validate_strings=True,
            length=20,
        ),
        default=AppKind.MOBILE,
        nullable=False,
    )
    # The hosts a website's pages are served from (site_auth); empty for a mobile app.
    allowed_hosts: Mapped[list[str]] = mapped_column(
        ARRAY(String(253)), default=list, nullable=False
    )

    # How long its events are kept: empty = the server's EVENT_RETENTION_DAYS, 0 = for ever, or a
    # number of days (docs/adrs/001).
    retention_days: Mapped[int | None] = mapped_column(Integer)

    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, index=True
    )

    # Free-form per-app settings: arbitrary JSON keys, so explicitly dict[str, Any].
    app_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
