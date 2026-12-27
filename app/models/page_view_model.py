"""One page view of a website, made from its events (docs/adrs/005)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class PageView(Base):
    """What the `screen_viewed` and `page_left` events of one view of one page say, together. The
    events are the source: visit_crud writes these rows, and can write them again."""

    __tablename__ = "page_views"

    app_id: Mapped[str] = mapped_column(String, primary_key=True)
    # A hash of the sender's view id, the visit, the visitor and the page; an event without a view id
    # stands alone, by its own id.
    view_key: Mapped[str] = mapped_column(String(36), primary_key=True)

    path: Mapped[str] = mapped_column(String, nullable=False)
    session_id: Mapped[str | None] = mapped_column(String)
    visitor_id: Mapped[str | None] = mapped_column(String)
    # False for a browser that keeps no id: its visitor and visit last one page and count as none.
    visitor_kept: Mapped[bool] = mapped_column(Boolean, nullable=False)

    # `screen_viewed` events: 1, or 0 when only the departure arrived.
    views: Mapped[int] = mapped_column(Integer, nullable=False)
    # The event the page view began with: its first `screen_viewed`, or else its first event.
    viewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_event_id: Mapped[UUID] = mapped_column(nullable=False)
    # The server's clock at its first event: what a time range and the retention go by.
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    status: Mapped[int | None] = mapped_column(Integer)
    # The sum of every stretch it was visible; the rest are the largest reported.
    visible_ms: Mapped[float | None] = mapped_column(Float)
    scroll_pct: Mapped[float | None] = mapped_column(Float)
    load_ms: Mapped[float | None] = mapped_column(Float)
    ttfb_ms: Mapped[float | None] = mapped_column(Float)
    fcp_ms: Mapped[float | None] = mapped_column(Float)
    lcp_ms: Mapped[float | None] = mapped_column(Float)
    inp_ms: Mapped[float | None] = mapped_column(Float)
    cls: Mapped[float | None] = mapped_column(Float)

    __table_args__ = (
        Index("ix_page_views_app_id_received_at", "app_id", "received_at"),
        Index("ix_page_views_app_id_session_id", "app_id", "session_id"),
        Index("ix_page_views_visitor_id", "visitor_id"),
    )
