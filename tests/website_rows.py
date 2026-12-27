"""For a test that writes a website's events straight to the table: their visits and page views."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.visit_crud import visit_crud


async def derive(db: AsyncSession, app_id: str = "www") -> None:
    await visit_crud.rebuild(db, app_id)
    for table in ("events", "page_views", "visits"):
        await db.execute(text(f"ANALYZE {table}"))
