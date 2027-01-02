# Copyright (c) 2026 Luxardo Labs
# SPDX-License-Identifier: MIT
"""LuxAnalytics: this site's tracking script and its visitors' posts, through its own domain.

Copy this file into a FastAPI site unchanged. What belongs to the site is passed in:

    luxanalytics = LuxAnalytics(
        dsn,  # the website's DSN, from its panel; empty turns counting off
        visitor_address=...,  # the address the site's own trusted-proxy code finds, or None
        may_count=...,  # whether this page may be counted
        has_consent=...,  # whether this visitor agreed to analytics
        shown_params=...,  # a product whose addresses hold ids: see page_name below; else leave it out
    )
    # In the outermost app, without a prefix, before the site's own routes and mounts.
    app.include_router(luxanalytics.router)

Give every page's template `luxanalytics.tag(request)` as `luxanalytics_tag`, include
luxanalytics_head.html in its <head>, and await `luxanalytics.close()` when the site stops. The guide is LuxAnalytics' docs/web-analytics.md.

The DSN holds the website's key. It goes to LuxAnalytics alone: never into a page, a log or an error.
"""

import asyncio
import base64
import inspect
import ipaddress
import json
import logging
import re
import time
from collections.abc import Callable, Collection, Coroutine, Iterator, Sequence
from contextvars import Context
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
from fastapi import APIRouter, Request, Response
from starlette.requests import ClientDisconnect
from starlette.routing import (
    Host,
    Match,
    Mount,
    NoMatchFound,
    WebSocketRoute,
    compile_path,
)

logger = logging.getLogger(__name__)

# The two routes by name, for the site's own code: each path is written once, in the router below.
SCRIPT_ROUTE = "luxanalytics.script"
VISITS_ROUTE = "luxanalytics.visits"

MAX_BODY = 64 * 1024
# The most LuxAnalytics takes in one post.
MAX_EVENTS = 20
# The longest address the script sends. Matching a route takes ever longer with an address' length.
MAX_ADDRESS = 2000
# Posts one visitor may make in a minute, counted by each of the site's processes for itself.
MAX_POSTS = 120
MAX_VISITORS_COUNTED = 20_000
# Posts under way at once, each with a connection of its own; one past it goes uncounted.
MAX_SENDING = 50
# Of them, one visitor's line, so that one cannot fill them all.
MAX_SENDING_EACH = 10
# httpx limits each step: connecting, its TLS, each write and each read.
STEP_SECONDS = httpx.Timeout(2, read=7)
# And this the whole, for an answer that comes a little at a time. The site's stop waits for its
# requests, and `docker stop` kills after 10 seconds.
MAX_ANSWER_SECONDS = 8.0
# How long the site's stop waits for the posts that are under way. It is longer than connecting and
# its TLS take: cancelled there, httpx leaves the connection open until Python clears it away.
MAX_CLOSE_SECONDS = 5.0

MAX_SCRIPT_BYTES = 512 * 1024
# How long a page may wait for the script.
MAX_SCRIPT_SECONDS = 3.0
SCRIPT_KEPT_SECONDS = 3600.0
RETRY_SECONDS = 60.0

# A page none of the site's routes answers: its address can hold anything.
UNKNOWN_PAGE = "/{unknown}"

# httpx's own errors, and what it lets through: the operating system's (a corrupt TLS record), and a
# redirect to an address that is none (InvalidURL, or a ValueError). TimeoutError is an OSError.
_NO_ANSWER = (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError)
_NOT_AN_ADDRESS = (httpx.InvalidURL, ValueError)

_DSN = re.compile(
    r"https?://[\w.~-]+@(?:[\w.-]+|\[[0-9a-f:.]+\])(?::\d+)?/api/v2/web/[\w-]+/events",
    re.ASCII | re.IGNORECASE,
)

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_dsn(value: str) -> bool:
    if not _DSN.fullmatch(value):
        return False
    try:
        url = httpx.URL(value)
        return bool(url.host) and (url.port is None or 0 < url.port <= 65535)
    except _NOT_AN_ADDRESS:
        return False


def _valid_address(value: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address(value or ""))
    except ValueError:
        return None


def _network(address: str, ipv6_prefix: int) -> str:
    """What is counted as one visitor: an IPv4 address, or the IPv6 network one line has whole.

    An IPv6 address that carries a visitor's IPv4 address (mapped, 6to4, Teredo, NAT64) is that one:
    its network is the tunnel's or the translator's, which many share.
    """
    ip = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(ip, ipaddress.IPv4Address):
        return str(ip)
    carried = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
    if carried:
        return str(carried)
    if ip in _NAT64:
        return str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return str(ipaddress.ip_network((ip, ipv6_prefix), strict=False))


@dataclass(frozen=True)
class _Named:
    """One of the site's routes."""

    path: re.Pattern[str]
    name: str  # as it is written: /stations/{station_id}
    rest: bool  # everything else of a mounted app or directory
    form: bool  # answers another method than GET


def _named(routes: Sequence[Any], prefix: str = "") -> Iterator[_Named]:
    """The routes that can answer a page, in the order the site tries them. One that is not understood
    is left out, and its pages are unknown."""
    for route in routes:
        # FastAPI keeps an included router's prefix beside its routes.
        included = getattr(route, "include_context", None)
        if included is not None:
            inner = included.included_router.routes
            yield from _named(inner, prefix + (included.prefix or ""))
            continue
        own = getattr(route, "path", None)
        if not isinstance(own, str) or isinstance(route, WebSocketRoute):
            continue
        mounted = isinstance(route, Mount)
        if mounted:
            yield from _named(route.routes, prefix + own)
        try:
            path, name, _ = compile_path(
                prefix + own + ("/{lx_rest:path}" if mounted else "")
            )
        except ValueError:
            # It names a parameter twice, as an app can that is mounted at one.
            continue
        methods = getattr(route, "methods", None) or ()
        form = bool(methods) and "GET" not in methods
        # What is left of an app is no page of it; of a directory, a file.
        name = name.replace("{lx_rest}", "{file}")
        yield _Named(
            path, UNKNOWN_PAGE if mounted and route.routes else name, mounted, form
        )


def _apart(sending: Coroutine[None, None, None]) -> asyncio.Task[None]:
    """A task with none of the request's context. A site that traces keeps its user there, and its
    tracing would add that to what goes to LuxAnalytics."""
    return Context().run(asyncio.create_task, sending)


@dataclass(frozen=True)
class Tag:
    """What a page that may be counted has in its <head>."""

    src: str  # where the script is: the mark holds it, so that accepting analytics can add it
    counted: bool  # the visitor agreed, so the script is there from the start


class LuxAnalytics:
    """One website's script, tag and posts, for the life of the process."""

    def __init__(
        self,
        dsn: str,
        *,
        visitor_address: Callable[[Request], str | None],
        may_count: Callable[[Request], bool],
        has_consent: Callable[[Request], bool],
        shown_params: Collection[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Calling an async one gives a coroutine, which would pass for a yes.
        if any(
            map(inspect.iscoroutinefunction, (visitor_address, may_count, has_consent))
        ):
            raise TypeError("LuxAnalytics' three functions are plain ones, not async")
        if isinstance(shown_params, str):
            raise TypeError("shown_params is a collection of names, such as {'slug'}")
        self._visitor_address = visitor_address
        self._may_count = may_count
        self._has_consent = has_consent
        self._shown_params = None if shown_params is None else frozenset(shown_params)
        self._pages: list[_Named] | None = None
        self._hosts: list[Host] = []
        self._now = clock
        self._asking: asyncio.Task[None] | None = None
        self._under_way: set[asyncio.Task[None]] = set()
        self._tls = httpx.create_ssl_context()
        self.connect(dsn, transport)

        self.router = APIRouter()
        self.router.add_api_route(
            "/_lx/b.js",
            self._serve_script,
            methods=["GET"],
            name="luxanalytics.script",
            include_in_schema=False,
        )
        self.router.add_api_route(
            "/_lx/e",
            self._take_visits,
            methods=["POST"],
            name="luxanalytics.visits",
            include_in_schema=False,
        )

    def connect(
        self, dsn: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """Start afresh with this DSN. A site's own tests name a fake LuxAnalytics with it."""
        dsn = dsn.strip()
        if dsn and not _is_dsn(dsn):
            # Never the value: it holds the key.
            raise ValueError(
                "The LuxAnalytics DSN must be empty or "
                "https://<key>@<host>/api/v2/web/<project id>/events"
            )
        self.enabled = bool(dsn)
        parts = urlsplit(dsn)
        server = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
        self._script_url = f"{server}/static/js/beacon.js"
        self._visits_url = f"{server}{parts.path}"
        self._authorization = b"Basic " + base64.b64encode(
            f"{parts.username or ''}:".encode()
        )
        self._transport = transport
        if self._asking is not None:
            self._asking.cancel()

        self._script = b""
        self._script_due = float("-inf")
        self._asking = None
        self._sending: dict[str, int] = {}
        self._minute = 0
        self._posts: dict[str, int] = {}

    def tag(self, request: Request) -> Tag | None:
        """What this page's <head> gets from LuxAnalytics.

        None on a page that may not be counted. On one that may, the script's address, for the mark
        that lets accepting analytics add it, and whether this visitor has agreed already.
        """
        if not self.enabled or self._may_count(request) is not True:
            return None
        prefix, outermost = self._outermost(request)
        try:
            # None for a page made before the site's app sees the request, by what is wrapped around it.
            if outermost is None:
                return None
            src = prefix + str(outermost.url_path_for(SCRIPT_ROUTE))
        except NoMatchFound:
            logger.warning("No page is counted: the router is not in the outermost app")
            return None
        return Tag(src=src, counted=self._has_consent(request) is True)

    def _outermost(self, request: Request) -> tuple[str, Any]:
        """The prefix a proxy takes off, and the outermost app's routes. Never the prefix of a
        mounted app, which can hold what the visitor's link says."""
        scope = request.scope
        prefix = scope.get("app_root_path", scope.get("root_path", "")).rstrip("/")
        return prefix, scope.get("router") or scope.get("app")

    def page_name(self, request: Request, address: str) -> str:
        """An address as LuxAnalytics gets it, where the site gives `shown_params`: its route, with
        the value of each parameter named there and the name of every other.

        With {"page"}, /stations/42/wind of /stations/{station_id}/{page} is /stations/{station_id}/wind.
        """
        prefix, outermost = self._outermost(request)
        if self._pages is None:
            # At the first visit: every router is included by then.
            self._pages = list(_named(outermost.routes))
            self._hosts = [r for r in outermost.routes if isinstance(r, Host)]
        path = unquote(address)
        if prefix:
            if path != prefix and not path.startswith(prefix + "/"):
                return UNKNOWN_PAGE
            path = path.removeprefix(prefix) or "/"
        # An app with a host of its own answers there, with routes that are not these.
        if len(address) > MAX_ADDRESS or any(
            host.matches(request.scope)[0] is not Match.NONE for host in self._hosts
        ):
            return UNKNOWN_PAGE
        # The first page that answers the address, and the first form.
        found: dict[bool, tuple[_Named, dict[str, str]]] = {}
        for page in self._pages:
            if page.form in found and not page.rest:
                continue
            if match := page.path.match(path):
                found.setdefault(page.form, (page, match.groupdict()))
                if page.rest:
                    # It answers all there is below it: no route after it does.
                    break
        if not found:
            return UNKNOWN_PAGE
        opened, values = found.get(False) or found[True]
        sent, _ = found.get(True) or found[False]
        name = sent.name if opened.rest else opened.name
        # A form's answer stays at the form's address, which a more general page can match as well:
        # a value is shown only where the two are one route.
        if sent.name == opened.name:
            for param in self._shown_params or ():
                if param in values:
                    value = quote(values[param], safe="/:@!$&'()*+,;=~")
                    name = name.replace(f"{{{param}}}", value)
        return name if name == UNKNOWN_PAGE else prefix + name

    def _with_names(self, request: Request, body: bytes) -> bytes | None:
        """The post with its pages by name; None for one that does not read as the script's."""
        try:
            post = json.loads(body)
            if len(post["events"]) > MAX_EVENTS:
                return None
            for event in post["events"]:
                event["path"] = self.page_name(request, event["path"])
                # A download, or the script an error was in, which can be the page itself. An
                # error in another site's script has that site's host here.
                if event.get("file", "").startswith("/"):
                    event["file"] = self.page_name(request, event["file"])
            return json.dumps(post).encode()
        except AttributeError, KeyError, RecursionError, TypeError, ValueError:
            return None

    async def close(self) -> None:
        """End what is under way, the posts only after MAX_CLOSE_SECONDS. A site may start again."""
        if self._asking is not None and not self._asking.done():
            self._asking.cancel()
            await asyncio.wait({self._asking})
        posts = {post for post in self._under_way if not post.done()}
        if posts:
            _, late = await asyncio.wait(posts, timeout=MAX_CLOSE_SECONDS)
            for post in late:
                post.cancel()
            if late:
                await asyncio.wait(late)

    def _client(self) -> httpx.AsyncClient:
        """A client for one request, closed with it.

        A shared one would hand on what a request leaves behind: a connection that is stuck or lost,
        a cookie of another visitor's answer, an event loop that has ended.
        """
        return httpx.AsyncClient(
            verify=self._tls, timeout=STEP_SECONDS, transport=self._transport
        )

    async def _serve_script(self) -> Response:
        script = await self._current_script()
        return Response(
            script,
            media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=3600" if script else "no-store"},
        )

    async def _current_script(self) -> bytes:
        """The script in hand. It is asked for once an hour, and a minute after a failure.

        Only a page with no copy to serve waits, and no longer than MAX_SCRIPT_SECONDS. The request
        for it goes on in a task of its own, so that giving up on it cancels nothing.
        """
        idle = self._asking is None or self._asking.done()
        if self.enabled and idle and self._script_due <= self._now():
            self._script_due = self._now() + RETRY_SECONDS
            self._asking = _apart(self._fetch_script())
        if not self._script and self._asking is not None and not self._asking.done():
            await asyncio.wait({self._asking}, timeout=MAX_SCRIPT_SECONDS)
        return self._script

    async def _fetch_script(self) -> None:
        try:
            async with (
                asyncio.timeout(MAX_ANSWER_SECONDS),
                self._client() as http,
                http.stream("GET", self._script_url) as answer,
            ):
                kind = answer.headers.get("content-type", "")
                if not answer.is_success or "javascript" not in kind:
                    logger.warning(
                        "LuxAnalytics did not answer with its script: status %s",
                        answer.status_code,
                    )
                    return
                script = b""
                async for chunk in answer.aiter_bytes():
                    script += chunk
                    if len(script) > MAX_SCRIPT_BYTES:
                        logger.warning("LuxAnalytics' script is too large")
                        return
        except _NO_ANSWER as exc:
            logger.warning("LuxAnalytics' script failed: %s", type(exc).__name__)
            return
        if script:
            self._script = script
            self._script_due = self._now() + SCRIPT_KEPT_SECONDS

    async def _take_visits(self, request: Request) -> Response:
        """One visitor's post: 413 over 64 KB, 429 over the limit, and otherwise always 204."""
        # A tab opened before the answer expired or the policy changed still has the script: without
        # a yes that holds now, what it sends goes no further.
        if not self.enabled or self._has_consent(request) is not True:
            return Response(status_code=204)
        address = _valid_address(self._visitor_address(request))
        if address is not None and self._over_limit(address):
            return Response(status_code=429)
        body = b""
        try:
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_BODY:
                    return Response(status_code=413)
        except ClientDisconnect:
            return Response(status_code=204)
        if address is None:
            # LuxAnalytics refuses a post without one.
            logger.warning("A visit is not counted: no valid visitor address")
            return Response(status_code=204)
        if self._shown_params is not None:
            named = self._with_names(request, body)
            if named is None:
                return Response(status_code=204)
            body = named
        line = _network(address, 48)
        sending = self._sending
        own = sending.get(line, 0)
        if own < MAX_SENDING_EACH and sum(sending.values()) < MAX_SENDING:
            sending[line] = own + 1
            post = _apart(self._send(request, body, address))
            self._under_way.add(post)

            def over(ended: asyncio.Task[None]) -> None:
                self._under_way.discard(ended)
                sending[line] -= 1
                if not sending[line]:
                    del sending[line]

            # The post ends by itself and holds its place until then, also when the site cancels
            # this request (the visitor left, or its time is up): the visit still counts.
            post.add_done_callback(over)
            await asyncio.wait({post})
        return Response(status_code=204)

    def _over_limit(self, address: str) -> bool:
        minute = int(self._now() // 60)
        if minute != self._minute:
            self._minute = minute
            self._posts = {}
        visitor = _network(address, 64)
        posts = self._posts.get(visitor, 0)
        if posts or len(self._posts) < MAX_VISITORS_COUNTED:
            self._posts[visitor] = posts + 1
        return posts >= MAX_POSTS

    async def _send(self, request: Request, body: bytes, address: str) -> None:
        """Pass a post on. One that fails goes uncounted, and the page does not notice."""
        # Only these: not the cookies, the browser's own Authorization or the Referer.
        headers = {
            b"Authorization": self._authorization,
            b"Content-Type": b"application/json",
            b"Origin": request.headers.get("origin", "").encode("latin-1"),
            b"User-Agent": request.headers.get("user-agent", "").encode("latin-1"),
            b"X-Visitor-Address": address.encode("latin-1", "replace"),
        }
        try:
            async with (
                asyncio.timeout(MAX_ANSWER_SECONDS),
                self._client() as http,
                http.stream(
                    "POST", self._visits_url, content=body, headers=headers
                ) as answer,
            ):
                # Its text stays unread, whatever its size.
                if answer.status_code != httpx.codes.NO_CONTENT:
                    logger.warning(
                        "LuxAnalytics refused a visit: status %s", answer.status_code
                    )
        except _NO_ANSWER as exc:
            logger.warning("A visit did not reach LuxAnalytics: %s", type(exc).__name__)
