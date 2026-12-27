"""One website's lock, held until the transaction ends (docs/adrs/005).

Posts share it. What rewrites or deletes the website's rows holds it alone, so it sees every event a post
has merged and no post merges into what it is deleting. Always taken before any row is written: a post
that waited for it while holding a row could deadlock."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

# The first of the lock's two numbers; the second is the app's.
_WEBSITE_ROWS = 211


async def share_website(db: AsyncSession, app_id: str) -> None:
    await db.execute(
        select(func.pg_advisory_xact_lock_shared(_WEBSITE_ROWS, func.hashtext(app_id)))
    )


async def hold_websites(db: AsyncSession, app_ids: Sequence[str]) -> None:
    for app_id in sorted(app_ids):
        await db.execute(
            select(func.pg_advisory_xact_lock(_WEBSITE_ROWS, func.hashtext(app_id)))
        )
