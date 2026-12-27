"""For tests of a website's pages: the visits a query is about, and the rows of events written straight
to the table."""

import fcntl
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import cycle
from pathlib import Path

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


@contextmanager
def heavy_turn() -> Iterator[None]:
    """Three tests of a large table at a time: more would leave the other workers' tests, some of which
    wait a second at most, without the database."""
    slots = [Path(tempfile.gettempdir()) / f"heavy-{n}" for n in range(3)]
    for slot in cycle(slots):
        with slot.open("w") as held:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.1)
                continue
            yield
            return
