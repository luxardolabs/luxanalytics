"""Security headers middleware for LuxAnalytics.

Adds CSP, X-Frame-Options, HSTS, and other security headers to all responses.
Ported from LuxWX pattern — all headers set in app, not nginx.
"""

from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# CSP directives — restrictive, all JS/CSS self-hosted
CSP_DIRECTIVES = {
    "default-src": "'self'",
    # Scripts: self + inline (for Alpine.js x-data, ECharts configs) + eval (for ECharts)
    "script-src": "'self' 'unsafe-inline' 'unsafe-eval'",
    # Styles: self + inline (for Tailwind utilities)
    "style-src": "'self' 'unsafe-inline'",
    # Images: self + data URIs (for inline SVGs/icons)
    "img-src": "'self' data:",
    # Fonts: self only
    "font-src": "'self'",
    # Connect: API calls to self only
    "connect-src": "'self'",
    # Frames: none
    "frame-src": "'none'",
    # Frame ancestors: none — the app frames nothing of its own (no <iframe> in templates)
    "frame-ancestors": "'none'",
    # Forms: only submit to self
    "form-action": "'self'",
    # Base URI: only self
    "base-uri": "'self'",
    # Object/embed: none
    "object-src": "'none'",
}
# Answers a browser may keep: versioned static files, and the API, which has no signed-in page.
_CACHEABLE_PREFIXES = ("/static/", "/api/")
CSP_HEADER = "; ".join(f"{key} {value}" for key, value in CSP_DIRECTIVES.items())


def apply_security_headers(request: Request, response: Response) -> None:
    """The app's security headers, on one response: SecurityHeadersMiddleware writes them on every
    answer it passes, and the emitted exception handler on each error it builds (a 500 is answered
    outside the middleware)."""
    response.headers["Content-Security-Policy"] = CSP_HEADER
    response.headers["X-Content-Type-Options"] = "nosniff"
    # Served only over TLS (nginx terminates HTTPS in every stack), so pin browsers to HTTPS.
    response.headers["Strict-Transport-Security"] = (
        "max-age=63072000; includeSubDomains"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=()"
    )
    # A page shows end users' data: the browser's Back button must not bring it back after sign-out
    if not request.scope["path"].startswith(_CACHEABLE_PREFIXES):
        response.headers.setdefault("Cache-Control", "no-store")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Adds security headers to all responses."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        apply_security_headers(request, response)
        return response
