"""One app's totals for one day, stored before that day's events are deleted (docs/adrs/001)."""

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import BigInteger, Date, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base_model import Base


class DailyTotal(Base):
    """Kept for good, so it names no one: no visitor, device, user or session id, and only screens
    that several visitors opened (retention_crud). The day is UTC, by the events' received_at."""

    __tablename__ = "daily_totals"

    app_id: Mapped[str] = mapped_column(String, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    events: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Distinct device ids: a browser for a website, an install for a mobile app.
    visitors: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Distinct session ids.
    visits: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # [{"screen": "/pricing", "views": 41}], busiest first; a website's screen is its page's path.
    screens: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    stored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
