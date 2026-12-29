"""Whose address a website's post is counted by, when the site's own server sends it
(docs/adrs/006-a-sites-server-may-speak-for-its-visitors.md).

One server sends every visitor's posts, from one address. With the website's key it names the visitor's
own, in X-Visitor-Address, and that address is believed. The limit in front of the sign-in checks cannot
ask the database, so it believes the keys it knows: every active website's, read when the app starts,
after a change to an app and once a minute (site_auth.know_websites), and between two reads each one the
endpoint finds right, until it refuses it. Any other post is counted by the address it came from."""

import hashlib
from collections.abc import Iterable
from ipaddress import ip_address

from starlette.requests import Request

from app.core.client_ip import client_ip_from_request
from app.core.dsn_auth import public_id_of

VISITOR_ADDRESS_HEADER = "x-visitor-address"

# Digests of a website and its key. Only a right key enters, so it holds as many as there are websites.
_known: set[str] = set()


def _digest(project_id: str, key: str) -> str:
    return hashlib.sha256(f"{project_id}:{key}".encode()).hexdigest()


def visitor_address(request: Request) -> str | None:
    """The address X-Visitor-Address names; None without one, or when it is no address."""
    named = request.headers.getlist(VISITOR_ADDRESS_HEADER)
    try:
        return str(ip_address(named[0].strip())) if len(named) == 1 else None
    except ValueError:
        return None


def know_only(keys: Iterable[tuple[str, str]]) -> None:
    """Exactly these (project_id, key): one that is not among them is forgotten."""
    right = {_digest(project_id, key) for project_id, key in keys}
    _known.intersection_update(right)
    _known.update(right)


def know_key(project_id: str, key: str) -> None:
    """The key is that website's: the database said so."""
    _known.add(_digest(project_id, key))


def forget_key(project_id: str, key: str) -> None:
    """The endpoint refused it: the website is gone, inactive, or has another key."""
    _known.discard(_digest(project_id, key))


def budget_address(request: Request, project_id: str) -> str:
    """The address the request limit counts a post to that website by."""
    address = visitor_address(request)
    key = public_id_of(request.headers.get("authorization"))
    if address and key and _digest(project_id, key) in _known:
        return address
    return client_ip_from_request(request)
