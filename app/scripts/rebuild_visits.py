"""Write every website's visits and page views again from its events (docs/adrs/005).

    python -m app.scripts.rebuild_visits

Safe to run at any time and again: each website is one transaction, during which its beacon's posts wait.
"""

import asyncio
import sys

from app.db.database import get_db_context
from app.models.enum_model import AppKind
from app.services.core.app_core_service import AppCoreService


async def main() -> int:
    async with get_db_context() as db:
        apps = await AppCoreService(db).get_all_apps(include_inactive=True)
    for app in apps:
        if app.kind == AppKind.WEB:
            async with get_db_context() as db:
                await AppCoreService(db).rebuild_visits(app.app_id)
            sys.stdout.write(f"{app.app_id}: rebuilt\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
