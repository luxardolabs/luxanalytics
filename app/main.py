"""The FastAPI application: middleware, exception handlers, routers, lifespan."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from alembic.config import Config
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from redis.exceptions import RedisError
from slowapi.errors import RateLimitExceeded
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.sessions import SessionMiddleware

from alembic import command
from app.api.v1.routers import router as api_router
from app.core.auth import get_session_secret
from app.core.config import settings
from app.core.instrumentation import (
    configure_app_tracing,
    export_otel_settings,
    instrument_database,
)
from app.core.limiter import limiter, rate_limit_exceeded_handler
from app.core.logging_config import configure_logging
from app.core.middleware import (
    LoggingMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    app_rate_limit_exceeded_handler,
)
from app.core.rate_limiter import AppRateLimitExceeded
from app.core.redis_client import close_redis_client
from app.core.same_origin import SameOriginMiddleware
from app.core.slash_redirect import SlashRedirect
from app.core.telemetry import current_trace_ids, shutdown_tracing
from app.core.trusted_host import AllowedHostsMiddleware
from app.crud.dashboard_session_crud import ensure_session_generation
from app.db.database import async_engine

# Every model registered on Base.metadata before anything migrates or queries.
from app.models import App, Device, Event  # noqa: F401
from app.schemas.event_schema import INGEST_BODY_COMPONENTS
from app.utils.exception_handlers import install_error_handlers
from app.utils.validation_handlers import request_validation_handler
from app.web.routers import router as web_router
from app.web.templates import error_templates


def configure_app_logging() -> None:
    """The fleet JSON logging, for every process that imports the app (idempotent)."""
    configure_logging(
        service="luxanalytics",
        version=settings.APP_VERSION,
        environment=settings.ENVIRONMENT,
        # uvicorn's access line logs every path and query string (end-user ids, searches); the
        # LoggingMiddleware line, by route template, replaces it.
        levels={"uvicorn.access": "WARNING"},
        trace_ids=current_trace_ids,
    )


configure_app_logging()
logger = logging.getLogger(__name__)

# The lifespan's shares of the stop budget (app/server_main.py): the database close, then Redis's close
# (which drains pending HMAC replay marks for up to REPLAY_CLOSE_DRAIN_SECONDS), then the trace
# flush, after the request drain and inside the container's 10 s stop grace.
ENGINE_DISPOSE_TIMEOUT_SECONDS = 2.0

# Startup's wait for the database: one deadline for the whole wait, each try bounded within it,
# so a database that is down retries, a slow one gets time to answer, and a frozen one fails the
# start at the deadline.
DB_WAIT_DEADLINE_SECONDS = 120.0
DB_CONNECT_ATTEMPT_SECONDS = 20.0
DB_WAIT_RETRY_SECONDS = 2.0
TRACE_FLUSH_TIMEOUT_MILLIS = 3000


async def run_migrations() -> None:
    """Run database migrations via Alembic."""
    try:
        logger.info("Running database migrations via Alembic...")

        alembic_cfg = Config("alembic.ini")

        def _run_upgrade(connection: Connection) -> None:
            alembic_cfg.attributes["connection"] = connection
            command.upgrade(alembic_cfg, "head")

        async with async_engine.begin() as conn:
            await conn.run_sync(_run_upgrade)

        logger.info("Database migrations completed successfully!")

    except Exception:
        # Refuse to serve on a schema the code does not match.
        logger.exception("Database migrations failed!")
        sys.exit(1)


async def wait_for_database() -> None:
    """Wait for the database to answer SELECT 1 within DB_WAIT_DEADLINE_SECONDS, trying every
    DB_WAIT_RETRY_SECONDS; each try gets DB_CONNECT_ATTEMPT_SECONDS or what is left of the
    deadline. Past the deadline startup fails and uvicorn exits 3; a try cut at the deadline first
    waits for asyncpg's shielded close of its connection (up to 2 s). A database that freezes
    after this wait (during migrations) is not covered: alembic runs unbounded."""
    logger.info("⏳ Waiting for database to be ready...")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + DB_WAIT_DEADLINE_SECONDS
    attempt = 0
    while (remaining := deadline - loop.time()) > 0:
        attempt += 1
        try:
            async with asyncio.timeout(min(DB_CONNECT_ATTEMPT_SECONDS, remaining)):
                async with async_engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
            logger.info("✅ Database is ready!")
            return
        except (SQLAlchemyError, OSError, TimeoutError) as e:
            logger.info(
                "Database not ready (attempt %s), waiting...",
                attempt,
                extra={"error": str(e) or type(e).__name__},
            )
            await asyncio.sleep(
                min(DB_WAIT_RETRY_SECONDS, max(0.0, deadline - loop.time()))
            )

    logger.error(
        "❌ Database did not become ready",
        extra={"attempts": attempt, "deadline_seconds": DB_WAIT_DEADLINE_SECONDS},
    )
    sys.exit(1)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup (wait for the database, migrate to head), then shutdown (close DB + Redis, flush
    traces), each close bounded so the whole shutdown fits the container's 10 s stop grace."""
    logger.info(
        "🚀 Starting Analytics Collector API with Dashboard",
        extra={
            "version": settings.APP_VERSION,
            "build_timestamp": settings.BUILD_TIMESTAMP,
        },
    )
    await wait_for_database()
    await run_migrations()
    # A session-state row lost from the table comes back at a fresh generation: everyone signs in
    # again, no revoked cookie returns
    await ensure_session_generation()
    logger.info("✅ Application startup completed successfully!")

    yield

    logger.info("Shutting down Analytics Collector API")
    try:
        # A database that stopped answering holds each connection's close; past the bound the
        # process exits with them open, and the server drops them.
        async with asyncio.timeout(ENGINE_DISPOSE_TIMEOUT_SECONDS):
            await async_engine.dispose()
        logger.info("Database connections closed")
    except TimeoutError:
        logger.warning(
            "Database connections not closed within the shutdown bound",
            extra={"timeout_seconds": ENGINE_DISPOSE_TIMEOUT_SECONDS},
        )
    try:
        await close_redis_client()
        logger.info("Redis connection closed")
    except (RedisError, OSError) as e:
        # Shutdown proceeds either way; record that the close failed instead of hiding it.
        logger.warning("Redis close failed during shutdown", extra={"error": str(e)})
    # Last, after the connections above are closed: it returns within TRACE_FLUSH_TIMEOUT_MILLIS
    # however the collector behaves.
    shutdown_tracing(timeout_millis=TRACE_FLUSH_TIMEOUT_MILLIS)


def _publish_ingest_schemas(app: FastAPI) -> None:
    """Add the ingest body's models (EventCreate, BatchEventRequest) to the OpenAPI components.
    The ingest routes declare their body by reference (INGEST_OPENAPI), not through a parameter,
    so FastAPI does not collect them. app.openapi() caches the dict it returns and serves it."""
    components = app.openapi().setdefault("components", {}).setdefault("schemas", {})
    components.update(INGEST_BODY_COMPONENTS)


# The cross-site guard reads an entry ending in "/" as a subtree, so "/api/v1/events/" exempts every
# route under it, the DSN route `/api/v1/events/{project_id}` and "/api/v1/events/public" included
# ("/api/v1/events/public" is also listed on its own). Every route there authenticates by HMAC or
# DSN, never by a cookie, so a cross-site POST carries no victim's session. A literal, because
# fw.auth_posts_refuse_cross_site must read the exemptions; fw.urls_from_route_names reds it as a
# literal path (escalated: the two conflict).
INGEST_PATHS = ("/api/v1/events/", "/api/v1/events/public")


def create_application() -> FastAPI:
    """Create and configure FastAPI application."""

    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        description="Analytics Event Collector API with Dashboard",
        docs_url="/docs" if settings.DEBUG else None,
        redoc_url="/redoc" if settings.DEBUG else None,
        openapi_url="/openapi.json" if settings.DEBUG else None,
        lifespan=lifespan,
        # FastAPI would add unredacted OTLP exporters from the OTEL environment at startup, for
        # metrics and logs too; configure_app_tracing is the one place tracing is configured.
        telemetry={"auto_configure": False},
        # SlashRedirect answers a path off by a trailing slash: safe methods only, relative.
        redirect_slashes=False,
    )
    app.router.default = SlashRedirect(app.router)

    # Tracing: the provider from the OTEL environment, then the instrumentors. With no endpoint
    # configure_tracing installs nothing and the instrumentors stay off.
    export_otel_settings()
    if configure_app_tracing():
        FastAPIInstrumentor.instrument_app(app)
        instrument_database(async_engine)

    # Static files (for CSS, JS, images)
    app.mount("/static", StaticFiles(directory="app/static"), name="static")

    # Include routers — web (HTMX/HTML) and API (JSON) separated. First, so the middleware below
    # can name the paths it treats specially by route name.
    app.include_router(web_router)
    app.include_router(api_router)

    # Middleware. Starlette's add_middleware PREPENDS, so the LAST one added is the OUTERMOST.
    # Effective order, outer -> inner: AllowedHosts, SameOrigin, SecurityHeaders, CORS, RateLimit,
    # Logging, Session. Host validation and the cross-site refusal (login CSRF,
    # FLEET-AUTH-SESSION-STANDARD §5) run before anything else touches the request and answer with
    # their own strict headers; every layer inside them is covered by SecurityHeaders.
    app.add_middleware(
        SessionMiddleware,
        secret_key=get_session_secret(),
        session_cookie="analytics_session",
        max_age=settings.DASHBOARD_SESSION_TIMEOUT,
        same_site="lax",
        https_only=True,
    )
    app.add_middleware(LoggingMiddleware)
    # RequestSizeLimitMiddleware disabled — nginx handles body size via client_max_body_size
    app.add_middleware(
        RateLimitMiddleware,
        exempt_paths=(
            app.url_path_for("system.health"),
            app.url_path_for("system.health_ready"),
            app.url_path_for("system.metrics"),
            *(p for p in (app.docs_url, app.openapi_url) if p),
        ),
        static_prefixes=(app.url_path_for("static", path=""),),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["*"],
    )
    # Outside CORS, the rate limit and logging, so their refusals and a preflight carry the page
    # policy; inside the two refusers below, which answer with a stricter policy of their own.
    app.add_middleware(SecurityHeadersMiddleware, environment=settings.ENVIRONMENT)
    # The SDK ingest routes authenticate by HMAC or DSN, never by a cookie, so a cross-site POST
    # there carries no victim's session: a WebView client (CORS_ORIGINS) posts with its own Origin.
    app.add_middleware(
        SameOriginMiddleware,
        allowed_hosts=settings.ALLOWED_HOSTS,
        cross_site_paths=INGEST_PATHS,
    )
    app.add_middleware(
        AllowedHostsMiddleware,
        allowed_hosts=settings.ALLOWED_HOSTS,
        # the container HEALTHCHECK (Dockerfile, compose.yml)
        health_paths=(
            app.url_path_for("system.health"),
            app.url_path_for("system.health_ready"),
        ),
    )

    # The canonical exception handler renders its error page/partial through this instance.
    app.state.templates = error_templates
    # The canonical handlers, on the app and on every sub-app mounted on it (after the mounts above).
    install_error_handlers(app)
    # A refused (422) request: JSON on /api, an HTML partial or page on the web routes, and a toast
    # for a route whose caller swaps nothing. Replaces the asset's validation handler on this app.
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    # Per-route limits (slowapi): the limiter is found on app.state; a refusal is a 429 + Retry-After.
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
    # The per-device and per-app limits (after authentication), answered like the IP limit's 429.
    app.add_exception_handler(AppRateLimitExceeded, app_rate_limit_exceeded_handler)

    _publish_ingest_schemas(app)

    return app


app = create_application()
