"""Redis-based distributed rate limiter with sliding window algorithm."""

import hashlib
import hmac
import json
import logging
import math
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Any

import redis.asyncio as redis
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from starlette.exceptions import HTTPException

from app.core.config import settings
from app.core.redis_client import OUTAGE_LOG_INTERVAL, get_redis_client

logger = logging.getLogger(__name__)

# A failing Redis check logs its traceback at most once per OUTAGE_LOG_INTERVAL, whatever the cause
# (the interval every Redis failure log keeps).


# The sliding window for one or more budgets as one Redis script: for every key, drop what left
# its window and count; only when every key has room for its cost are `cost` members (each
# unique) added to each. All or nothing, one round trip, atomic. ARGV: now, member, then per key
# window, limit, cost. Returns {allowed, refused key index (1-based, 0 when allowed), count of the
# refused key (the first key's count after adding when allowed), when every refused key has room
# again (empty when one never will), as a string carrying every digit of the double ('%.17g': a
# rounded time can land just before the real one, making Retry-After a second short)}. With
# several keys refused, the one with the latest such time is reported, so waiting it admits the
# batch.
_SLIDING_WINDOW = """
local now, member = tonumber(ARGV[1]), ARGV[2]
local refused, refused_count, ready = 0, 0, -1
for i, key in ipairs(KEYS) do
    local window = tonumber(ARGV[3 * i])
    local limit, cost = tonumber(ARGV[3 * i + 1]), tonumber(ARGV[3 * i + 2])
    redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
    local count = redis.call('ZCARD', key)
    if count + cost > limit then
        local rank = count + cost - limit - 1
        local freeing = redis.call('ZRANGE', key, rank, rank, 'WITHSCORES')
        local at = math.huge
        if freeing[2] then
            at = tonumber(freeing[2]) + window
        end
        if at > ready then
            refused, refused_count, ready = i, count, at
        end
    end
end
if refused > 0 then
    if ready == math.huge then
        return {0, refused, refused_count, ''}
    end
    return {0, refused, refused_count, string.format('%.17g', ready)}
end
local first = 0
for i, key in ipairs(KEYS) do
    local window, cost = tonumber(ARGV[3 * i]), tonumber(ARGV[3 * i + 2])
    for j = 1, cost do
        redis.call('ZADD', key, now, member .. ':' .. j)
    end
    redis.call('EXPIRE', key, window + 1)
    if i == 1 then
        first = redis.call('ZCARD', key)
    end
end
return {1, 0, first, ''}
"""


class RedisOutage:
    """What the Redis rate limit failures have logged: when the last traceback went out (None:
    none yet), whether the failures since the last working check include one, and how many checks
    failed since that working check."""

    def __init__(self) -> None:
        self.clock: Callable[[], float] = time.monotonic
        self.last_logged: float | None = None
        self.logged = False
        self.failed_checks = 0


# One per process, like Redis itself.
redis_outage = RedisOutage()


# Takes back what _SLIDING_WINDOW added for one admission: KEYS are the same keys, ARGV the member
# then each key's cost; removes member:1 .. member:cost from each. Members already expired are
# simply absent.
_REFUND = """
for i, key in ipairs(KEYS) do
    for j = 1, tonumber(ARGV[i + 1]) do
        redis.call('ZREM', key, ARGV[1] .. ':' .. j)
    end
end
return 1
"""


def _rate_limit_requests() -> int:
    return settings.RATE_LIMIT_REQUESTS


def _rate_limit_window() -> int:
    return settings.RATE_LIMIT_WINDOW


class RateLimiter:
    """
    Distributed rate limiter using Redis with sliding window algorithm.
    Falls back to in-memory rate limiting if Redis is not available.
    """

    def __init__(
        self,
        requests_per_window: int | None = None,
        window_seconds: int | None = None,
        key_prefix: str = "rate_limit",
        default_requests: Callable[[], int] = _rate_limit_requests,
        default_window: Callable[[], int] = _rate_limit_window,
        memory_identifiers_max: int = 10_000,
    ) -> None:
        # Unset, a limit is read from settings when it is used, so one long-lived limiter (whose
        # in-memory fallback window must outlive a request) follows the configured value.
        self._requests_per_window = requests_per_window
        self._window_seconds = window_seconds
        self._default_requests = default_requests
        self._default_window = default_window
        self.key_prefix = key_prefix
        # The in-memory fallback holds at most this many identifiers, evicting the least recently
        # used: an identifier can be client-chosen (a device id), so it must not grow without
        # bound while Redis is down. An evicted identifier starts again with a full budget.
        self.memory_identifiers_max = memory_identifiers_max
        # Fallback in-memory storage
        # identifier -> [(request time, cost)] within the window, least recently used first
        self._memory_storage: OrderedDict[str, list[tuple[datetime, int]]] = (
            OrderedDict()
        )

    @property
    def requests_per_window(self) -> int:
        if self._requests_per_window is None:
            return self._default_requests()
        return self._requests_per_window

    @requests_per_window.setter
    def requests_per_window(self, value: int) -> None:
        self._requests_per_window = value

    @property
    def window_seconds(self) -> int:
        if self._window_seconds is None:
            return self._default_window()
        return self._window_seconds

    @window_seconds.setter
    def window_seconds(self, value: int) -> None:
        self._window_seconds = value

    async def is_allowed(
        self, identifier: str, cost: int = 1
    ) -> tuple[bool, dict[str, Any]]:
        """
        Check if request is allowed under rate limit.

        Returns:
            Tuple of (is_allowed, metadata)
            metadata contains: remaining, reset_time, retry_after
        """
        refused, metadata, _spent = await admit([Budget(self, identifier, cost)])
        return refused is None, metadata

    def _memory_entries(
        self, identifier: str, window_start: datetime
    ) -> list[tuple[datetime, int]]:
        """The identifier's requests still in the window, marked most recently used."""
        entries = [
            entry
            for entry in self._memory_storage.pop(identifier, [])
            if entry[0] > window_start
        ]
        while len(self._memory_storage) >= self.memory_identifiers_max:
            self._memory_storage.popitem(last=False)
        self._memory_storage[identifier] = entries
        return entries

    def _memory_refund(self, identifier: str, when: datetime, cost: int) -> None:
        """Remove the entry an admission added at `when`, if it is still held."""
        entries = self._memory_storage.get(identifier)
        if entries is not None and (when, cost) in entries:
            entries.remove((when, cost))


@dataclass(frozen=True)
class Budget:
    """One budget a request spends: `cost` against `identifier` in `limiter`'s window."""

    limiter: RateLimiter
    identifier: str
    cost: int


@dataclass(frozen=True)
class Spent:
    """What one admission spent, so `refund` can give it back: in Redis, the unique member prefix
    its entries carry; in memory, the time they were added at. Neither is set when nothing was
    spent (a refused admission)."""

    budgets: Sequence[Budget]
    redis_member: str | None = None
    memory_at: datetime | None = None


def _allowed(count: int, budget: Budget, now: float) -> dict[str, Any]:
    return {
        "allowed": True,
        "remaining": max(0, budget.limiter.requests_per_window - count),
        "reset": int(now + budget.limiter.window_seconds),
        "retry_after": None,
    }


def _refused(ready_at: float | None, budget: Budget, now: float) -> dict[str, Any]:
    # Rounded up: an entry leaves the window only once its full age has passed, so a client that
    # waits exactly retry_after must find room. Nothing to wait for (the cost exceeds the limit
    # itself): a whole window.
    retry_after = (
        max(1, math.ceil(ready_at - now))
        if ready_at is not None
        else budget.limiter.window_seconds
    )
    return {
        "allowed": False,
        "remaining": 0,
        "reset": int(now + retry_after),
        "retry_after": retry_after,
    }


async def admit(
    budgets: Sequence[Budget],
) -> tuple[int | None, dict[str, Any], Spent]:
    """Spend every budget, or none: (None, the first budget's metadata, what was spent) when each
    has room, else (the index of the budget without room that is last to have it again, its
    metadata, a Spent of nothing) and nothing is spent. Redis being unreachable (no connection, so
    the script was never sent) falls back to each limiter's in-memory window. So does a script that
    was sent but whose reply timed out: the memory window decides, admitting and spending there
    only when it has room. It holds only the checks made while Redis failed, so an honest client is
    rarely charged twice, and a lost reply is never a free admission. A failing check logs its
    traceback at most once per OUTAGE_LOG_INTERVAL, and the first working check after a logged
    failure logs the recovery."""
    redis_client = await get_redis_client()
    if redis_client:
        try:
            result = await _admit_redis(redis_client, budgets)
        except _ReplyTimedOut as lost:
            # swallowed-exceptions: handled, not dropped: the memory window decides (below).
            _check_failed(lost)
            refused, metadata, spent = _admit_memory(budgets)
            if refused is None:
                # The script may have spent in Redis as well: a refund gives back both.
                spent = Spent(
                    budgets, redis_member=lost.member, memory_at=spent.memory_at
                )
            return refused, metadata, spent
        except (RedisError, OSError) as failed:
            # swallowed-exceptions: handled, not dropped: Redis being unreachable falls back to
            # the in-memory windows, so requests stay limited. Anything else is a bug and raises.
            _check_failed(failed)
        else:
            if redis_outage.logged:
                logger.info(
                    "Redis rate limit check recovered",
                    extra={"failed_checks": redis_outage.failed_checks},
                )
                redis_outage.logged = False
            redis_outage.failed_checks = 0
            return result
    return _admit_memory(budgets)


def _check_failed(error: Exception) -> None:
    """Count a failed Redis check, logging its traceback at most once per OUTAGE_LOG_INTERVAL."""
    redis_outage.failed_checks += 1
    now = redis_outage.clock()
    last = redis_outage.last_logged
    if last is None or now - last >= OUTAGE_LOG_INTERVAL:
        logger.error("Redis rate limit check failed", exc_info=error)
        redis_outage.last_logged = now
        redis_outage.logged = True


class _ReplyTimedOut(Exception):
    """The script was sent and its reply timed out: it may have added `member`'s entries."""

    def __init__(self, member: str) -> None:
        super().__init__("Redis rate limit reply timed out")
        self.member = member


async def refund(spent: Spent) -> None:
    """Give back what an admission spent, for a request that then failed to do its work. A refund
    that cannot reach Redis is dropped with a warning: the entries leave the window on their own."""
    if spent.redis_member is not None:
        redis_client = await get_redis_client()
        if redis_client:
            try:
                await redis_client.eval(
                    _REFUND,
                    len(spent.budgets),
                    *(f"{b.limiter.key_prefix}:{b.identifier}" for b in spent.budgets),
                    spent.redis_member,
                    *(b.cost for b in spent.budgets),
                )
            except RedisError, OSError:
                # swallowed-exceptions: handled, not dropped: the failed request's own error is
                # the one the caller needs, and the unrefunded entries expire with their window.
                logger.warning("Redis rate limit refund failed", exc_info=True)
    if spent.memory_at is not None:
        for budget in spent.budgets:
            budget.limiter._memory_refund(
                budget.identifier, spent.memory_at, budget.cost
            )


async def _admit_redis(
    redis_client: redis.Redis, budgets: Sequence[Budget]
) -> tuple[int | None, dict[str, Any], Spent]:
    now = time.time()
    member = uuid.uuid4().hex
    args: list[Any] = [repr(now), member]
    for budget in budgets:
        args += [
            budget.limiter.window_seconds,
            budget.limiter.requests_per_window,
            budget.cost,
        ]
    # The session holds one connection, checked out and connected on entry: a failure there is
    # before anything was sent, and raises as it is. From the eval on, the script may have run.
    async with redis_client.client() as session:
        try:
            allowed, refused_key, count, ready = await session.eval(
                _SLIDING_WINDOW,
                len(budgets),
                *(f"{b.limiter.key_prefix}:{b.identifier}" for b in budgets),
                *args,
            )
        except (RedisTimeoutError, TimeoutError) as timed_out:
            raise _ReplyTimedOut(member) from timed_out
    if int(allowed):
        spent = Spent(budgets, redis_member=member)
        return None, _allowed(int(count), budgets[0], now), spent
    index = int(refused_key) - 1
    refused = _refused(float(ready) if ready else None, budgets[index], now)
    return index, refused, Spent(budgets)


def _admit_memory(
    budgets: Sequence[Budget],
) -> tuple[int | None, dict[str, Any], Spent]:
    now = datetime.now(UTC)
    held = []
    # The refused budget last to have room again: (index, when; None for never)
    refused: tuple[int, float | None] | None = None
    for index, budget in enumerate(budgets):
        limiter = budget.limiter
        window_start = now - timedelta(seconds=limiter.window_seconds)
        entries = limiter._memory_entries(budget.identifier, window_start)
        count = sum(cost for _, cost in entries)
        excess = count + budget.cost - limiter.requests_per_window
        if excess > 0:
            # Room once the entry that frees `excess` units, oldest first, leaves the window.
            ready_at = None
            freed = 0
            for when, cost in entries:
                freed += cost
                if freed >= excess:
                    ready_at = when.timestamp() + limiter.window_seconds
                    break
            if refused is None or (
                refused[1] is not None and (ready_at is None or ready_at > refused[1])
            ):
                refused = (index, ready_at)
        held.append((entries, count))
    if refused is not None:
        index, ready_at = refused
        return (
            index,
            _refused(ready_at, budgets[index], now.timestamp()),
            Spent(budgets),
        )
    for budget, (entries, _count) in zip(budgets, held, strict=True):
        entries.append((now, budget.cost))
    first_count = held[0][1] + budgets[0].cost
    return (
        None,
        _allowed(first_count, budgets[0], now.timestamp()),
        Spent(budgets, memory_at=now),
    )


# Per-app budgets that differ from RATE_LIMIT_*: app_id -> (requests, window seconds). Empty:
# every app has the default.
APP_LIMITS: dict[str, tuple[int, int]] = {}


class AppRateLimiter(RateLimiter):
    """Rate limiter specifically for app_id based limiting."""

    def __init__(self) -> None:
        super().__init__(key_prefix="app_rate_limit")
        # An app with its own budget gets its own limiter, so the shared one is never
        # reconfigured for every app after it.
        self._own_budgets: dict[str, RateLimiter] = {}

    async def check_app_limit(
        self, app_id: str, cost: int = 1
    ) -> tuple[bool, dict[str, Any]]:
        """Check rate limit for specific app_id."""
        if app_id in APP_LIMITS:
            requests, window = APP_LIMITS[app_id]
            own = self._own_budgets.get(app_id)
            if own is None or (own.requests_per_window, own.window_seconds) != (
                requests,
                window,
            ):
                own = RateLimiter(requests, window, key_prefix=self.key_prefix)
                self._own_budgets[app_id] = own
            return await own.is_allowed(app_id, cost)
        return await self.is_allowed(app_id, cost)


class IPRateLimiter(RateLimiter):
    """Rate limiter for IP-based limiting."""

    def __init__(self) -> None:
        super().__init__(key_prefix="ip_rate_limit")

    async def check_ip_limit(
        self, ip_address: str, cost: int = 1
    ) -> tuple[bool, dict[str, Any]]:
        """Check rate limit for specific IP address."""
        return await self.is_allowed(ip_address, cost)


def _static_rate_limit_requests() -> int:
    return settings.STATIC_RATE_LIMIT_REQUESTS


class StaticRateLimiter(RateLimiter):
    """Rate limiter for a client's requests to /static: a budget apart from the page limit, much
    wider, so a page's assets never spend the pages' budget and a flood of assets is still bounded."""

    def __init__(self) -> None:
        super().__init__(
            key_prefix="static_rate_limit", default_requests=_static_rate_limit_requests
        )


def limit_headers(metadata: dict[str, Any], limit: int) -> dict[str, str]:
    """What every 429 says about its limit, the IP limit's and the ingest and app limits' alike."""
    return {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": str(metadata.get("reset", 0)),
        "Retry-After": str(metadata.get("retry_after") or 60),
    }


class AppRateLimitExceeded(HTTPException):
    """An authenticated app, one of its devices, or the client's address is over its budget: a 429
    with the limit's own window, carrying `error` as its message."""

    def __init__(
        self,
        metadata: dict[str, Any],
        limit: int,
        error: str = "App rate limit exceeded",
    ) -> None:
        super().__init__(
            status_code=429, detail=error, headers=limit_headers(metadata, limit)
        )
        self.metadata = metadata
        self.limit = limit
        self.error = error


# One per process: its in-memory fallback window (Redis down) has to outlive a request.
_app_limiter = AppRateLimiter()


async def enforce_app_rate_limit(app_id: str) -> None:
    """The per-app request limit on the signed stats read (verify_hmac_app), counted after the
    signature verifies, so no one without the secret spends the app's budget. Ingest is held to
    enforce_ingest_limits instead. A Redis failure falls back to the process's in-memory window, as
    the IP limit does."""
    allowed, metadata = await _app_limiter.check_app_limit(app_id)
    if allowed:
        return
    logger.warning(
        "App rate limit exceeded",
        extra={"app_id": app_id, "retry_after": metadata.get("retry_after")},
    )
    raise AppRateLimitExceeded(metadata, _app_limiter.requests_per_window)


def _ip_rate_limit_events() -> int:
    return settings.IP_RATE_LIMIT_EVENTS


def _site_rate_limit_events() -> int:
    """Half the app's ceiling, so one network cannot have everyone else's events refused, and never
    under one address's budget."""
    return max(settings.IP_RATE_LIMIT_EVENTS, settings.APP_RATE_LIMIT_EVENTS // 2)


def _device_rate_limit_events() -> int:
    return settings.DEVICE_RATE_LIMIT_EVENTS


def _app_rate_limit_events() -> int:
    return settings.APP_RATE_LIMIT_EVENTS


def _ingest_rate_limit_window() -> int:
    return settings.INGEST_RATE_LIMIT_WINDOW


# Ingest is limited in events, per client address, per device and per app. One of each per
# process, like _app_limiter.
_ip_event_limiter = RateLimiter(
    key_prefix="ip_event_limit",
    default_requests=_ip_rate_limit_events,
    default_window=_ingest_rate_limit_window,
)
_site_event_limiter = RateLimiter(
    key_prefix="site_event_limit",
    default_requests=_site_rate_limit_events,
    default_window=_ingest_rate_limit_window,
)
_device_limiter = RateLimiter(
    key_prefix="device_event_limit",
    default_requests=_device_rate_limit_events,
    default_window=_ingest_rate_limit_window,
)
_app_event_ceiling = RateLimiter(
    key_prefix="app_event_ceiling",
    default_requests=_app_rate_limit_events,
    default_window=_ingest_rate_limit_window,
)


# IPv6 prefixes whose low 32 bits are an IPv4 client's address: the NAT64 well-known prefix
# (RFC 6052), SIIT's IPv4-translated form (RFC 2765) and the deprecated IPv4-compatible form.
# Decoding them cannot be gamed from a real network: a client's request is a completed TCP
# connection, so its address is one that routes back to it, and these prefixes route to no host's
# own /64 (a translator or tunnel owns them, and the IPv4 it carries is the one it saw). The local-use
# NAT64 prefix 64:ff9b:1::/48 is left out: where the IPv4 sits in it depends on the translator's
# prefix length, which the server is not told, so it keeps its /64.
_IPV4_IN_LOW_BITS = (
    ip_network("64:ff9b::/96"),
    ip_network("::ffff:0:0:0/96"),
    ip_network("::/96"),
)


def _embedded_ipv4(address: IPv6Address) -> IPv4Address | None:
    """The IPv4 client an IPv6 address carries (IPv4-mapped, 6to4, Teredo, or one of the
    translator forms above), or None for a native IPv6 address."""
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        return address.teredo[1]
    if any(address in prefix for prefix in _IPV4_IN_LOW_BITS):
        return IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def address_identifier(client_ip: str) -> str:
    """One budget per client: an IPv4 address (the one an IPv6 address carries included: mapped,
    6to4, translated or tunnelled), or a native IPv6 address's /64, which one host or subscriber holds
    whole and could otherwise spread a flood over."""
    try:
        address = ip_address(client_ip)
    except ValueError:
        return client_ip
    if isinstance(address, IPv6Address):
        embedded = _embedded_ipv4(address)
        if embedded is not None:
            return str(embedded)
        return str(IPv6Network((int(address), 64), strict=False))
    return str(address)


# IPv6 is handed out to a home or an office as a /48 to a /56, so one of them holds up to 65,536
# /64s, each a client budget of its own.
IPV6_SITE_PREFIX = 48


def site_identifier(client_ip: str) -> str | None:
    """The /48 a native IPv6 client is in; None for IPv4, whose address is the whole budget."""
    try:
        address = ip_address(client_ip)
    except ValueError:
        return None
    if not isinstance(address, IPv6Address) or _embedded_ipv4(address) is not None:
        return None
    return str(IPv6Network((int(address), IPV6_SITE_PREFIX), strict=False))


_PROCESS_KEY = secrets.token_hex(32)


def address_key(identifier: str) -> str:
    """An address as a limit stores it. Redis writes its keys to disk, and an address is never kept
    (docs/adrs/002-what-is-collected-and-what-never-is.md). Keyed, because a plain hash of an IPv4
    address is undone by hashing them all. The key outlives a restart where one is configured."""
    secret = settings.DASHBOARD_SESSION_SECRET or _PROCESS_KEY
    return hmac.new(
        f"rate-limit:{secret}".encode(), identifier.encode(), hashlib.sha256
    ).hexdigest()


def _device_identifier(app_id: str, device_id: str | None) -> str:
    """One fixed-length key per (app, device): a device id is client-chosen, of any content."""
    return hashlib.sha256(json.dumps([app_id, device_id]).encode()).hexdigest()


async def enforce_ingest_limits(
    app_id: str, client_ip: str, events_per_device: Mapping[str | None, int]
) -> Spent:
    """The ingest limits, for a batch that authenticated (HMAC or DSN) and parsed, counted in
    events and spent all or nothing: the batch against its client address's budget (and an IPv6 client's /48's), each device's
    events against that device's, and the batch against the app's ceiling.

    An ingest credential (the DSN's public_id, an HMAC key id) ships in the app binary, so a budget
    keyed on the app alone is one anyone can spend. The device limit is the tight one: a runaway
    device is refused without costing the app's other devices. Device ids are client-chosen, so
    the address limit bounds what one client can send under any number of them, and the app
    ceiling, set above several addresses' worth, bounds a flood spread over many. Events with no
    device_id share one budget per app. A refused batch spends nothing. Returns what the batch
    spent: `refund` gives it back when the batch then fails to store."""
    total = sum(events_per_device.values())
    site = site_identifier(client_ip)
    budgets = [
        Budget(_ip_event_limiter, address_key(address_identifier(client_ip)), total),
        *([Budget(_site_event_limiter, address_key(site), total)] if site else []),
        *(
            Budget(_device_limiter, _device_identifier(app_id, device_id), count)
            for device_id, count in events_per_device.items()
        ),
        Budget(_app_event_ceiling, app_id, total),
    ]
    refused, metadata, spent = await admit(budgets)
    if refused is None:
        return spent
    limiter = budgets[refused].limiter
    if limiter in (_ip_event_limiter, _site_event_limiter):
        error = "Rate limit exceeded"
    elif limiter is _device_limiter:
        error = "Device rate limit exceeded"
    else:
        error = "App rate limit exceeded"
    logger.warning(
        error, extra={"app_id": app_id, "retry_after": metadata.get("retry_after")}
    )
    raise AppRateLimitExceeded(metadata, limiter.requests_per_window, error)
