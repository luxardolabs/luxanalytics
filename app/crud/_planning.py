"""For queries that join many of a website's rows to many: how the database may join them."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def never_row_by_row(db: AsyncSession) -> None:
    """Until the transaction ends, no join reads one side again for each row of the other, unless there
    is no other way. The planner picks that when it expects a few rows, and it expects none of a website
    the last ANALYZE did not see: 30,000 visits against 30,000 then take minutes. The penalty that rules
    it out would also make the planner compile the rest (jit), which costs more than it saves."""
    await db.execute(
        select(
            func.set_config("enable_nestloop", "off", True),
            func.set_config("jit", "off", True),
        )
    )
