import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

from fastapi import HTTPException, Request, status
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.request_path import requested_path, with_requested_query
from app.core.request_route import route_template
from app.core.safe_redirect import safe_redirect_target
from app.crud.dashboard_session_crud import (
    advance_session_generation,
    read_session_generation,
)

logger = logging.getLogger(__name__)

# The session key of a development process that sets no DASHBOARD_SESSION_SECRET.
_PROCESS_SECRET = secrets.token_urlsafe(32)


def get_session_secret() -> str:
    """The configured session secret; a development start without one gets a random key per process.
    Production refuses to start without it (Settings.production_is_safe)."""
    if settings.DASHBOARD_SESSION_SECRET:
        return settings.DASHBOARD_SESSION_SECRET

    return _PROCESS_SECRET


def verify_credentials(username: str, password: str) -> bool:
    """Check dashboard credentials in constant time, so response timing leaks nothing about them.

    Both comparisons always run (no short-circuit) for the same reason.
    """
    # surrogatepass: a form's own charset can decode to a lone surrogate, which strict UTF-8 refuses
    user_ok = secrets.compare_digest(
        username.encode(errors="surrogatepass"), settings.DASHBOARD_USERNAME.encode()
    )
    pass_ok = secrets.compare_digest(
        password.encode(errors="surrogatepass"), settings.DASHBOARD_PASSWORD.encode()
    )
    return user_ok and pass_ok


def _credential_mark() -> str:
    """What a session carries of the credential that opened it, so a changed username or password
    ends it (FLEET-AUTH-SESSION-STANDARD §2.5). Keyed by the session secret, never a bare hash: the
    cookie's holder can read it."""
    credential = f"{settings.DASHBOARD_USERNAME}\0{settings.DASHBOARD_PASSWORD}"
    return hmac.new(
        get_session_secret().encode(), credential.encode(), hashlib.sha256
    ).hexdigest()


# The server-side half of logout (FLEET-AUTH-SESSION-STANDARD §2.1). The session is a signed cookie,
# so clearing it in one browser leaves a copied cookie valid until it expires. Each cookie carries
# the session generation it signed in under (the database's one session-state row); logout advances
# the generation, and a cookie of any other generation is refused: one dashboard account, so a
# logout signs out every session.


class SessionStoreError(Exception):
    """The session generation cannot be read or written: no session is accepted, no logout is
    complete."""


async def _session_generation() -> int:
    """The generation a session must carry to be accepted.

    Raises SessionStoreError when the database is unreachable or the row is missing (app startup
    writes it, migration 011 creates it), so the caller fails closed: a session that cannot be
    checked against the last logout is refused.
    """
    try:
        generation = await read_session_generation()
    except (SQLAlchemyError, OSError) as exc:
        raise SessionStoreError("the session generation cannot be read") from exc
    if generation is None:
        raise SessionStoreError("the session generation row is missing")
    return generation


async def current_session_generation() -> int | None:
    """The generation a new sign-in records, or None when sessions cannot be checked right now
    (login asks first, so it never opens a session the next request would refuse)."""
    try:
        return await _session_generation()
    except SessionStoreError:
        logger.exception("The session store is unavailable")
        return None


async def _authenticated_user(
    request: Request, check_logout: bool = True
) -> str | None:
    """The signed-in username, or None: no session, expired, opened with a credential changed
    since, or revoked by a logout.

    Raises SessionStoreError when the generation cannot be checked. ``check_logout=False`` asks
    the cookie alone (in date, signed in), for a logout, whose write checks the generation.
    """
    # A refused cookie is left as it is: it is refused on every request, and login replaces it
    session = request.session
    username = session.get("username")
    login_time = session.get("login_time")
    generation = session.get("generation")
    # A session with no login time cannot be checked against a timeout, nor one with no
    # generation against a logout
    if not session.get("authenticated") or not username or not login_time:
        return None
    if not isinstance(username, str) or not isinstance(login_time, str):
        return None
    if not isinstance(generation, int) or isinstance(generation, bool):
        return None
    # Opened with a username or password that has been changed since
    mark = session.get("credential")
    if not isinstance(mark, str) or not secrets.compare_digest(
        mark.encode(), _credential_mark().encode()
    ):
        return None
    login_dt = datetime.fromisoformat(login_time)
    # Absolute session maximum, counted from login
    if (
        datetime.now(UTC) - login_dt
    ).total_seconds() > settings.DASHBOARD_SESSION_TIMEOUT:
        return None

    if not check_logout:
        return username

    # Revoked by a logout since this session signed in
    if generation != await _session_generation():
        return None

    return username


async def get_current_user(request: Request) -> str | None:
    """The signed-in username, or None: no session, expired, revoked, or uncheckable (fail closed)."""
    try:
        return await _authenticated_user(request)
    except SessionStoreError:
        logger.exception("Cannot read the session generation; refusing the session")
        return None


def _login_url(request: Request, next_url: str) -> str:
    return safe_redirect_target(
        f"{request.app.url_path_for('auth.login_page')}?next={quote(next_url, safe='/')}"
    )


def _page_of(request: Request) -> str:
    """The page an htmx request was sent from (HX-Current-URL), as a path on this site: where its
    sign-in returns to. The request's own path is a fragment, or a route that takes no GET."""
    overview = str(request.app.url_path_for("dashboard.overview.page"))
    try:
        page = urlsplit(request.headers.get("hx-current-url", ""))
    except ValueError:  # a malformed bracketed host, which no browser sends
        return overview
    return safe_redirect_target(
        f"{page.path}?{page.query}" if page.query else page.path, overview
    )


async def require_auth(request: Request) -> str:
    """Dependency to require authentication for protected routes. A page is redirected to the login
    page. An htmx request is sent there by HX-Redirect: a browser follows a 303 inside the XHR, and
    the login page would be swapped into the panel that asked."""
    user = await get_current_user(request)

    if not user:
        is_api = request.scope["path"].startswith("/api/")
        if request.headers.get("hx-request") == "true" and not is_api:
            logger.info(
                "Unauthenticated access attempt",
                extra={"route": route_template(request)},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sign in to continue",
                headers={"HX-Redirect": _login_url(request, _page_of(request))},
            )
        # Store the requested URL to redirect after login, its path as requested: decoded, an id
        # holding "?", "#" or "/" would land on another row, and a newline would fail the redirect.
        next_url = with_requested_query(requested_path(request.scope), request.scope)

        # Redirect to login page
        logger.info(
            "Unauthenticated access attempt", extra={"route": route_template(request)}
        )
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": _login_url(request, next_url)},
        )

    return user


def create_session(request: Request, username: str, generation: int) -> None:
    """Create a new authenticated session under the current session generation."""
    request.session.clear()
    request.session["authenticated"] = True
    request.session["username"] = username
    request.session["login_time"] = datetime.now(UTC).isoformat()
    request.session["generation"] = generation
    request.session["credential"] = _credential_mark()

    logger.info("User logged in", extra={"username": username})


async def revoke_sessions(request: Request) -> None:
    """Log out: clear this browser's cookie, and revoke every session on the server.

    The generation advances only from the one this cookie carries, in a single compare-and-advance:
    an anonymous request, or a cookie a logout already revoked, changes nothing, with or without a
    readable database, so neither can sign the operator out.

    Raises SessionStoreError when the database cannot be written: the cookie is cleared, but other
    sessions are NOT revoked, and the caller must say so.
    """
    # The cookie alone (in date, signed in): whether its generation is current is the write's test
    username = await _authenticated_user(request, check_logout=False)
    generation = request.session.get("generation")
    request.session.clear()
    if username is None or not isinstance(generation, int):
        return
    try:
        advanced = await advance_session_generation(generation)
    except (SQLAlchemyError, OSError) as exc:
        raise SessionStoreError("the session generation cannot be advanced") from exc
    if advanced:
        logger.info("User logged out", extra={"username": username})
