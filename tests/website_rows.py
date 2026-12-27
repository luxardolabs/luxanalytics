"""For tests of a website's pages: the visits a query is about, and the rows of events written straight
to the table."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import visit_crud
from app.schemas.web_analytics_schema import ValueVisits, WebSelection


async def derive(db: AsyncSession, app_id: str = "www") -> None:
    await visit_crud.rebuild(db, app_id)
    for table in ("events", "page_views", "visits"):
        await db.execute(text(f"ANALYZE {table}"))


def last_hours(app_id: str, hours: int, **filters: str) -> WebSelection:
    """The website's visits of the last `hours` (0: ever) that match the filters."""
    now = datetime.now(UTC)
    return WebSelection(
        app_id, now - timedelta(hours=hours) if hours else None, now, filters
    )


def counts(rows: list[ValueVisits]) -> list[tuple[str, int]]:
    return [(row.value, row.visits) for row in rows]
