"""One visit to a website, made from its events (docs/adrs/005)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Float, Index, Integer, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class Visit(Base):
    """How a visitor arrived, where they began and ended, and how much they did. The events are the
    source: visit_crud writes these rows, and can write them again. A visit counts once it has a page
    view: a row without one holds what arrived before it."""

    __tablename__ = "visits"

    app_id: Mapped[str] = mapped_column(String, primary_key=True)
    session_id: Mapped[str] = mapped_column(String, primary_key=True)
    visitor_id: Mapped[str] = mapped_column(String, nullable=False)

    # The event the visit began with, by the browser's clock: its first page view, or else its first
    # event. The arrival columns below are that event's.
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    first_event_id: Mapped[UUID] = mapped_column(nullable=False)
    # The same for its end: the exit page is this event's.
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_event_id: Mapped[UUID] = mapped_column(nullable=False)
    # The server's clock at its first event: what a time range and the retention go by.
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    page_views: Mapped[int] = mapped_column(Integer, nullable=False)
    # Links followed, files downloaded, forms sent and the actions the site names.
    actions: Mapped[int] = mapped_column(Integer, nullable=False)
    # What they were, each once, as the dashboard names them: the first DID_KEPT by name.
    did: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, server_default="{}"
    )
    visible_ms: Mapped[float | None] = mapped_column(Float)

    entry: Mapped[str | None] = mapped_column(String)
    exit: Mapped[str | None] = mapped_column(String)
    host: Mapped[str | None] = mapped_column(String)
    referrer_host: Mapped[str | None] = mapped_column(String)
    utm_source: Mapped[str | None] = mapped_column(String)
    utm_medium: Mapped[str | None] = mapped_column(String)
    utm_campaign: Mapped[str | None] = mapped_column(String)
    utm_term: Mapped[str | None] = mapped_column(String)
    utm_content: Mapped[str | None] = mapped_column(String)
    country: Mapped[str | None] = mapped_column(String)
    region: Mapped[str | None] = mapped_column(String)
    city: Mapped[str | None] = mapped_column(String)
    browser: Mapped[str | None] = mapped_column(String)
    os: Mapped[str | None] = mapped_column(String)
    device_type: Mapped[str | None] = mapped_column(String)

    __table_args__ = (
        Index("ix_visits_app_id_received_at", "app_id", "received_at"),
        Index("ix_visits_visitor_id", "visitor_id"),
    )
