"""Which website a beacon post belongs to, and which visitor sent it. A page can keep no secret, so
nothing here proves who a visitor is: the project names the site, and the browser's Origin must be one of
the site's own hosts. The site's own server can keep one: with the website's key, the visitor's address it
names is believed (docs/adrs/006-a-sites-server-may-speak-for-its-visitors.md)."""

import asyncio
import logging
import secrets
from typing import Annotated, NamedTuple
from urllib.parse import urlsplit

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_ip import client_ip_from_request
from app.core.dsn_auth import public_id_of
from app.core.site_sender import forget_key, know_key, know_only, visitor_address
from app.core.telemetry import create_service_span, record_exception_in_span
from app.db.database import get_db, get_db_context
from app.models.enum_model import AppKind
from app.services.core.app_core_service import AppCoreService

logger = logging.getLogger(__name__)

# A connection that went silent answers nothing: this ends the wait.
READ_SECONDS = 20


def origin_host(origin: str | None) -> str | None:
    """The host an Origin header names; None when it names none."""
    try:
        return urlsplit(origin or "").hostname
    except ValueError:
        logger.debug("Unreadable Origin header")
        return None


class _Reads:
    """Two reads can overlap, and the one that started first may end last: its rows are the older."""

    def __init__(self) -> None:
        self._started = 0
        self._applied = 0

    def start(self) -> int:
        self._started += 1
        return self._started

    def is_newest(self, read: int) -> bool:
        """Whether no later read has been applied; this one then counts as applied."""
        if read < self._applied:
            return False
        self._applied = read
        return True


_reads = _Reads()


async def know_websites() -> None:
    """Every active website's key, and no other. Known before the first post, a site's server is never
    counted as one visitor while others spend its budget on posts that are refused; a key that was
    replaced, or whose website is off, is believed no more."""
    read = _reads.start()
    async with get_db_context() as db:
        keys = await AppCoreService(db).website_keys()
    if _reads.is_newest(read):
        know_only(keys)


async def know_websites_again() -> None:
    """The same while the app runs: the keys known stay as they are when the database cannot say. A
    trace of its own: the request it may follow is answered, and does not fail with it."""
    with create_service_span("Jobs", "website_keys", root=True):
        try:
            async with asyncio.timeout(READ_SECONDS):
                await know_websites()
        except Exception as exc:  # swallow: logged, and read again within the minute (added 2026-12-28)
            record_exception_in_span(exc)
            logger.exception("The websites' keys could not be read")


class SitePost(NamedTuple):
    app_id: str
    # Read for the location and the limits, and never stored or logged.
    client_ip: str


async def verify_site(
    request: Request,
    project_id: str,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
    origin: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> SitePost:
    """The active website `project_id` names, for a page on one of its hosts, and the visitor's
    address: the connection's, or the one the site's server names beside the website's key."""
    # Postgres text cannot hold a NUL: a project id with one names no project.
    app = (
        None
        if "\x00" in project_id
        else await AppCoreService(db).get_app_by_project_id(project_id)
    )
    key = public_id_of(authorization)
    if app is None or app.kind != AppKind.WEB:
        if key:
            forget_key(project_id, key)
            # Not the project id: a sender may have put its key there.
            logger.warning("Web batch refused: no active website has its project id")
        raise HTTPException(status_code=404, detail="Invalid project")
    if authorization is not None:
        if key is None or not secrets.compare_digest(
            key.encode(), app.public_id.encode()
        ):
            if key:
                forget_key(project_id, key)
            logger.warning(
                "Web batch refused: its key is not the website's",
                extra={"app_id": app.app_id},
            )
            raise HTTPException(status_code=401, detail="Invalid app credentials")
        # Before the checks a visitor can fail on purpose: those posts too are counted by the visitor's
        # address, never by the server's, which every other visitor shares.
        know_key(project_id, key)
    if origin_host(origin) not in app.allowed_hosts:
        logger.warning(
            "Web batch refused: its Origin is not one of the site's hosts",
            extra={"app_id": app.app_id},
        )
        raise HTTPException(status_code=403, detail="Origin not allowed")
    if authorization is None:
        return SitePost(app.app_id, client_ip_from_request(request))
    address = visitor_address(request)
    if address is None:
        # Counted by the server's own, every visitor would share one place and one budget.
        logger.warning(
            "Web batch refused: X-Visitor-Address is not one valid address",
            extra={"app_id": app.app_id},
        )
        raise HTTPException(
            status_code=400, detail="X-Visitor-Address must be the visitor's address"
        )
    return SitePost(app.app_id, address)
