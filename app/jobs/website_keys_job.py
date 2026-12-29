"""Reads the websites' keys again every minute, in each process (docs/adrs/006): a key replaced or
switched off through another process is believed by the request limit for no longer than that."""

import asyncio

from app.core.site_auth import know_websites_again
from app.core.telemetry import create_service_span

PASS_SECONDS = 60


async def _run_forever() -> None:
    while True:
        await asyncio.sleep(PASS_SECONDS)
        with create_service_span("Jobs", "website_keys", root=True):
            await know_websites_again()


def start_website_keys() -> asyncio.Task[None]:
    return asyncio.create_task(_run_forever(), name="website-keys")


async def stop_website_keys(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.wait({task})
