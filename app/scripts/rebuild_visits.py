"""Write every website's visits and page views again from its events, deleted websites' too
(docs/adrs/005).

    python -m app.scripts.rebuild_visits

Safe to run at any time and again. Each website is one transaction, during which posts to that website are
refused after a second, so its visits of that time are lost: pick a quiet hour for a large one. What comes
back from events whose visit was deleted is in the ADR.
"""

import asyncio
import sys

from app.db.database import get_db_context
from app.services.core.app_core_service import AppCoreService


async def main() -> int:
    async with get_db_context() as db:
        websites = await AppCoreService(db).website_ids()
    for app_id in websites:
        async with get_db_context() as db:
            await AppCoreService(db).rebuild_visits(app_id)
        sys.stdout.write(f"{app_id}: rebuilt\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
