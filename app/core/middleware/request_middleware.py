import asyncio
import logging
import time
import zlib
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message

from app.core.client_ip import client_ip_from_request
from app.core.config import settings
from app.core.rate_limiter import (
    IPRateLimiter,
    RateLimiter,
    StaticRateLimiter,
    address_identifier,
    address_key,
    limit_headers,
)
from app.core.request_route import route_template
from app.core.site_sender import budget_address
from app.utils.v1_errors import refuse

logger = logging.getLogger(__name__)


class InflatedTooLarge(Exception):
    """The body decompresses past the request size limit (a decompression bomb)."""


def inflate_body(body: bytes, limit: int) -> tuple[bytes, bool] | None:
    """(decoded body, whether it was the legacy raw format), or None when it is neither.

    Decodes at most `limit` bytes and raises InflatedTooLarge past it: this runs before any
    authentication, so an unbounded inflate let one small anonymous request exhaust memory."""
    for wbits, legacy in ((zlib.MAX_WBITS, False), (-zlib.MAX_WBITS, True)):
        inflater = zlib.decompressobj(wbits)
        # swallowed-exceptions: a format probe, not a dropped item. The next format is tried, and
        # a body that neither decodes returns None, which the caller refuses.
        try:
            out = inflater.decompress(body, limit + 1)
        except zlib.error:
            continue
        if len(out) > limit or inflater.unconsumed_tail:
            raise InflatedTooLarge
        if not inflater.eof:
            continue  # truncated stream: try the other format, else undecodable
        return out, legacy
    return None


class LoggingMiddleware(BaseHTTPMiddleware):
    """Log all requests and capture raw body for HMAC verification."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Skip body processing for non-API routes (form POSTs need the stream intact)
        if not request.url.path.startswith("/api/"):
            start_time = time.time()
            response = await call_next(request)
            process_time = time.time() - start_time
            logger.info(
                "Request completed",
                extra={
                    "method": request.method,
                    # The route's template, never the URL: it holds end-user ids and searches
                    "route": route_template(request),
                    "process_time": round(process_time, 4),
                    "status": response.status_code,
                },
            )
            return response

        start_time = time.time()

        # Capture raw body for HMAC verification (API routes only)
        # Check if RequestSizeLimitMiddleware already read the body
        body = getattr(request.state, "body", None)
        content_encoding = request.headers.get("content-encoding", "").lower()

        if request.method in ["POST", "PUT", "PATCH"] and body is None:
            body = await request.body()
            # Store raw body in request state for HMAC verification
            request.state.raw_body = body

            # `Content-Encoding: deflate` is zlib (RFC 1950) per RFC 9110 §8.4.1.2, and that is what
            # the Swift SDK >= 1.1.0 sends. Raw DEFLATE (RFC 1951) is legacy-client support: SDK
            # <= 1.0.2 sent NSData.compressed(using: .zlib), which is raw despite its name, and
            # installed apps keep sending it until their users update (LUXANALYTI-69).
            if content_encoding == "deflate":
                try:
                    decoded = inflate_body(body, settings.MAX_REQUEST_SIZE)
                except InflatedTooLarge:
                    logger.warning(
                        "Compressed body inflates past the size limit",
                        extra={"body_size": len(body)},
                    )
                    return await refuse(request, 413, "Decompressed body too large")
                if decoded is None:
                    logger.warning(
                        "Undecodable deflate body", extra={"body_size": len(body)}
                    )
                    return await refuse(request, 400, "Invalid compressed data")
                body_for_processing, legacy = decoded
                logger.debug(
                    "Request decompressed",
                    extra={
                        "format": "raw deflate (legacy SDK)" if legacy else "zlib",
                        "original_size": len(body),
                        "decompressed_size": len(body_for_processing),
                    },
                )
            else:
                # Use original body if not compressed
                body_for_processing = body

            # Store the processed body for easy access
            request.state.processed_body = body_for_processing

            # Re-create request stream for downstream processing
            async def receive() -> Message:
                return {"type": "http.request", "body": body_for_processing}

            request._receive = receive

        # Named fields only: the full header map carried Authorization, Cookie and the HMAC
        # signature into the logs (repo.log_fields_explicit).
        logger.debug(
            "Request started",
            extra={
                "method": request.method,
                "content_type": request.headers.get("content-type"),
                "user_agent": request.headers.get("user-agent"),
                "key_id": request.headers.get("x-key-id"),
                "body_size": len(body) if body else 0,
                "compressed": content_encoding == "deflate",
            },
        )

        # Process request
        try:
            response = await call_next(request)
            process_time = time.time() - start_time

            logger.debug(
                "Request completed",
                extra={
                    "method": request.method,
                    # The route's template, never the URL: a client can put its key in the path
                    "route": route_template(request),
                    "status_code": response.status_code,
                    "process_time": round(process_time, 4),
                },
            )

            response.headers["X-Process-Time"] = str(process_time)
            return response

        except Exception:
            process_time = time.time() - start_time
            logger.exception(
                "Request failed",
                extra={
                    "method": request.method,
                    # The route's template, never the URL: a client can send any query string
                    "route": route_template(request),
                    "process_time": round(process_time, 4),
                },
            )
            raise


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Redis-based distributed rate limiting with in-memory fallback."""

    def __init__(
        self,
        app: ASGIApp,
        exempt_paths: Sequence[str] = (),
        static_prefixes: Sequence[str] = (),
        site_prefix: str | None = None,
    ) -> None:
        super().__init__(app)
        # System endpoints (health, metrics, docs) the app resolves by route name and passes in
        self.exempt_paths = frozenset(exempt_paths)
        # Mounts of read-only files with no database (static), each ending in "/" so that only
        # paths under the mount match, never a sibling that shares its first letters. Held to a
        # wider budget of their own, not the pages'.
        self.static_prefixes = tuple(static_prefixes)
        # Where a site's server may name its visitor's address (app.core.site_sender).
        self.site_prefix = site_prefix
        self.ip_limiter = IPRateLimiter()
        self.static_limiter = StaticRateLimiter()
        # Fallback in-memory storage for backwards compatibility
        self.requests: defaultdict[str, list[datetime]] = defaultdict(list)
        self.lock = asyncio.Lock()

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Skip rate limiting for health check and other system endpoints
        # The path the router matches (scope), not request.url.path: URL parsing drops tab, CR
        # and LF, so `/s%09tatic/x` would read as a static path here and route as something else.
        path = request.scope["path"]
        if path in self.exempt_paths:
            return await call_next(request)
        limiter: RateLimiter = (
            self.static_limiter
            if path.startswith(self.static_prefixes)
            else self.ip_limiter
        )

        # The real client behind the proxy; request.client is nginx for every caller.
        # Read here and never logged (docs/adrs/002-what-is-collected-and-what-never-is.md).
        client_ip = (
            budget_address(
                request, path.removeprefix(self.site_prefix).partition("/")[0]
            )
            if self.site_prefix and path.startswith(self.site_prefix)
            else client_ip_from_request(request)
        )
        # One budget per client, not per address: an IPv6 host holds a whole /64 and an IPv4
        # client may arrive inside an IPv6 address (the ingest address budget's key).
        budget_key = address_key(address_identifier(client_ip))

        # Decide FIRST, then run the request exactly once. The try covers only the limit
        # check: wrapping call_next in it routed every exception the app raised into the
        # Redis fallback, which swallowed it and ran the request a second time.
        try:
            allowed, ip_metadata = await self._redis_decision(limiter, budget_key)
        except Exception:
            # A Redis outage is handled and logged inside the limiter; what reaches here is a bug.
            logger.exception("Request limit check failed, using in-memory fallback")
            allowed, ip_metadata = await self._memory_decision(limiter, budget_key)

        if not allowed:
            return await refuse(
                request,
                429,
                "Rate limit exceeded",
                limit_headers(ip_metadata, limiter.requests_per_window),
            )

        try:
            response = await call_next(request)
        except ClientDisconnect:
            # Client disconnected during processing
            logger.debug(
                "Client disconnected during request processing",
                extra={"route": route_template(request)},
            )
            return await refuse(request, 499, "Client closed request")

        # A 429 another limit answered carries its own window; never overwrite it with the IP's.
        if ip_metadata.get("allowed") and response.status_code != 429:
            response.headers["X-RateLimit-Limit"] = str(limiter.requests_per_window)
            response.headers["X-RateLimit-Remaining"] = str(
                ip_metadata.get("remaining", 0)
            )
            response.headers["X-RateLimit-Reset"] = str(ip_metadata.get("reset", 0))

        return response

    async def _redis_decision(
        self, limiter: RateLimiter, budget_key: str
    ) -> tuple[bool, dict[str, Any]]:
        """The IP limit: whether to proceed, and the limiter's metadata."""
        ip_allowed, ip_metadata = await limiter.is_allowed(budget_key)

        if not ip_allowed:
            logger.warning(
                "Rate limit exceeded",
                extra={"retry_after": ip_metadata.get("retry_after")},
            )
            return False, ip_metadata

        # The per-device and per-app limits are not decided here: they need the authenticated app
        # and the parsed batch (app.core.rate_limiter.enforce_ingest_limits, enforce_app_rate_limit).
        return True, ip_metadata

    async def _memory_decision(
        self, limiter: RateLimiter, budget_key: str
    ) -> tuple[bool, dict[str, Any]]:
        """In-memory IP limit for when Redis is unavailable: whether to proceed, and when to retry."""
        now = datetime.now(UTC)
        window_start = now - timedelta(seconds=limiter.window_seconds)
        budget_key = f"{limiter.key_prefix}:{budget_key}"

        async with self.lock:
            # Clean old requests
            self.requests[budget_key] = [
                req_time
                for req_time in self.requests[budget_key]
                if req_time > window_start
            ]

            # Check rate limit
            if len(self.requests[budget_key]) >= limiter.requests_per_window:
                logger.warning(
                    "Rate limit exceeded (in-memory)",
                    extra={
                        "requests_count": len(self.requests[budget_key]),
                    },
                )
                return False, {"retry_after": limiter.window_seconds}

            # Add current request
            self.requests[budget_key].append(now)

        return True, {}


class RequestSizeLimitMiddleware(BaseHTTPMiddleware):
    """Middleware to enforce request body size limits."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self.max_size = settings.MAX_REQUEST_SIZE

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Only check size for API routes — web form POSTs need the stream intact
        if not request.url.path.startswith("/api/"):
            return await call_next(request)

        # Check Content-Length header
        content_length = request.headers.get("content-length")

        if content_length:
            content_size = int(content_length)
            if content_size > self.max_size:
                logger.warning(
                    "Request body too large",
                    extra={
                        "content_length": content_length,
                        "max_size": self.max_size,
                    },
                )
                return await refuse(
                    request,
                    413,
                    f"Request body too large: at most {self.max_size} bytes",
                )

        # For requests without Content-Length, check during streaming
        if request.method in ["POST", "PUT", "PATCH"]:
            body_size = 0
            body_chunks = []

            try:
                async for chunk in request.stream():
                    body_size += len(chunk)
                    if body_size > self.max_size:
                        logger.warning(
                            "Request body exceeded limit during streaming",
                            extra={
                                "size_read": body_size,
                                "max_size": self.max_size,
                            },
                        )
                        return await refuse(
                            request,
                            413,
                            f"Request body too large: at most {self.max_size} bytes",
                        )
                    body_chunks.append(chunk)
            except ClientDisconnect:
                # Client disconnected while streaming - this is normal
                logger.debug(
                    "Client disconnected during request streaming",
                    extra={"bytes_read": body_size},
                )
                # Return early with a 499 Client Closed Request status
                return await refuse(request, 499, "Client closed request")

            # Store the body for later use
            body = b"".join(body_chunks)
            request.state.body = body

            # Recreate the request with the stored body
            async def receive() -> Message:
                return {"type": "http.request", "body": body}

            request._receive = receive

        return await call_next(request)
