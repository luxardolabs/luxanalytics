"""Whose address a website's post is counted by, when the site's own server sends it
(docs/adrs/006-a-sites-server-may-speak-for-its-visitors.md).

One server sends every visitor's posts, from one address. With the website's key it names the visitor's
own, in X-Visitor-Address, and that address is believed. The limit in front of the sign-in checks cannot
ask the database, so it believes a key that was right for that website a moment ago; any other post, the
first of a server's among them, is counted by the address it came from."""

import hashlib
import time
from ipaddress import ip_address

from starlette.requests import Request

from app.core.client_ip import client_ip_from_request
from app.core.dsn_auth import public_id_of

VISITOR_ADDRESS_HEADER = "x-visitor-address"
ACCEPTED_SECONDS = 60.0

# {digest of a website and its key: when it stops being believed}. Only a right key enters, so it holds as
# many as there are websites.
_accepted: dict[str, float] = {}


def _digest(project_id: str, key: str) -> str:
    return hashlib.sha256(f"{project_id}:{key}".encode()).hexdigest()


def visitor_address(request: Request) -> str | None:
    """The address X-Visitor-Address names; None without one, or when it is no address."""
    named = request.headers.getlist(VISITOR_ADDRESS_HEADER)
    try:
        return str(ip_address(named[0].strip())) if len(named) == 1 else None
    except ValueError:
        return None


def accept_key(project_id: str, key: str) -> None:
    """The key is that website's: it was checked against the database."""
    _accepted[_digest(project_id, key)] = time.monotonic() + ACCEPTED_SECONDS


def budget_address(request: Request, project_id: str) -> str:
    """The address the request limit counts a post to that website by."""
    address = visitor_address(request)
    key = public_id_of(request.headers.get("authorization"))
    if (
        address
        and key
        and _accepted.get(_digest(project_id, key), 0.0) > time.monotonic()
    ):
        return address
    return client_ip_from_request(request)
