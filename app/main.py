"""The FastAPI application: middleware, exception handlers, routers, lifespan."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from redis.exceptions import RedisError
from starlette.middleware.sessions import SessionMiddleware

from app.api.v1.routers import router as api_v1_router
from app.api.v2.routers import router as api_v2_router
from app.core.auth import get_session_secret
from app.core.config import settings
from app.core.instrumentation import (
    configure_app_tracing,
    export_otel_settings,
    instrument_database,
)
from app.core.limiter import limiter
from app.core.logging_config import configure_logging
from app.core.middleware import (
    FormBodyLimitMiddleware,
    LoggingMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    apply_security_headers,
)
from app.core.redis_client import close_redis_client
from app.core.same_origin import SameOriginMiddleware
from app.core.site_auth import know_websites
from app.core.slash_redirect import SlashRedirect
from app.core.telemetry import current_trace_ids, shutdown_tracing
from app.core.trusted_host import AllowedHostsMiddleware
from app.crud.dashboard_session_crud import ensure_session_generation
from app.db.database import AsyncSessionLocal, async_engine
from app.db.db_wait import wait_for_database
from app.jobs.retention_job import start_retention, stop_retention
from app.jobs.website_keys_job import start_website_keys, stop_website_keys

# Every model registered on Base.metadata before anything migrates or queries.
from app.models import App, Device, Event  # noqa: F401
from app.schemas.envelope_schema import ERROR_RESPONSES
from app.schemas.event_schema import INGEST_BODY_COMPONENTS
from app.schemas.web_event_schema import WEB_BODY_COMPONENTS
from app.utils.exception_handlers import install_error_handlers
from app.utils.v1_errors import (
    V1_ERROR_RESPONSES,
    PastTheGuards,
    PlainGuardRefusals,
)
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
TRACE_FLUSH_TIMEOUT_MILLIS = 3000


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup (wait for the database: the emitted db-wait, whose DatabaseWaitError makes uvicorn
    exit 3), then shutdown (close DB + Redis, flush traces), each close bounded so the whole
    shutdown fits the container's 10 s stop grace. The deploy migrates, never the start
    (luxarch --playbook alembic, "Deploying")."""
    logger.info(
        "🚀 Starting Analytics Collector API with Dashboard",
        extra={
            "version": settings.APP_VERSION,
            "build_timestamp": settings.BUILD_TIMESTAMP,
        },
    )
    await wait_for_database(AsyncSessionLocal)
    # A session-state row lost from the table comes back at a fresh generation: everyone signs in
    # again, no revoked cookie returns
    await ensure_session_generation()
    await know_websites()
    retention = start_retention()
    website_keys = start_website_keys()
    logger.info("✅ Application startup completed successfully!")

    yield

    logger.info("Shutting down Analytics Collector API")
    try:
        # A database that stopped answering holds each connection's close; past the bound the
        # process exits with them open, and the server drops them. The jobs end first: each may
        # hold one.
        async with asyncio.timeout(ENGINE_DISPOSE_TIMEOUT_SECONDS):
            await stop_website_keys(website_keys)
            await stop_retention(retention)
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
        logger.warning(
            "Redis close failed during shutdown",
            extra={"error_type": type(e).__name__},
            exc_info=True,
        )
    # Last, after the connections above are closed: it returns within TRACE_FLUSH_TIMEOUT_MILLIS
    # however the collector behaves.
    shutdown_tracing(timeout_millis=TRACE_FLUSH_TIMEOUT_MILLIS)


def _publish_ingest_schemas(app: FastAPI) -> None:
    """Add the ingest bodies' models (EventCreate, BatchEventRequest, WebEventBatch) to the OpenAPI
    components. The ingest routes declare their body by reference (INGEST_OPENAPI, WEB_OPENAPI), not through a parameter,
    so FastAPI does not collect them. app.openapi() caches the dict it returns and serves it."""
    components = app.openapi().setdefault("components", {}).setdefault("schemas", {})
    components.update(INGEST_BODY_COMPONENTS)
    components.update(WEB_BODY_COMPONENTS)


# The cross-site guard reads an entry ending in "/" as a subtree, so "/api/v1/events/" exempts every
# route under it, the DSN route `/api/v1/events/{project_id}` and "/api/v1/events/public" included
# ("/api/v1/events/public" is also listed on its own). Every route there authenticates by HMAC or
# DSN, or names a website (the beacon), never by a cookie, so a cross-site POST carries no victim's session. A literal, because
# fw.auth_posts_refuse_cross_site must read the exemptions; fw.urls_from_route_names reds it as a
# literal path (escalated: the two conflict).
INGEST_PATHS = (
    "/api/v1/events/",
    "/api/v1/events/public",
    "/api/v2/events/",
    "/api/v2/events/public",
    "/api/v2/web/",
)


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
        # Every 4XX and 5XX answer in the spec is the one error model install_error_handlers sends.
        responses=ERROR_RESPONSES,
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
    app.include_router(api_v1_router, prefix="/api/v1", responses=V1_ERROR_RESPONSES)
    app.include_router(api_v2_router, prefix="/api/v2")

    # Middleware. Starlette's add_middleware PREPENDS, so the LAST one added is the OUTERMOST.
    # Effective order, outer -> inner: PlainGuardRefusals, AllowedHosts, SameOrigin, PastTheGuards,
    # SecurityHeaders, CORS, RateLimit,
    # Logging, Session, FormBodyLimit. Host validation and the cross-site refusal (login CSRF,
    # FLEET-AUTH-SESSION-STANDARD §5) run before anything else touches the request and answer with
    # their own strict headers; every layer inside them is covered by SecurityHeaders.
    # Innermost, so its refusals are logged, limited and carry the page policy like any answer.
    app.add_middleware(FormBodyLimitMiddleware)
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
        site_prefix=app.url_path_for(
            "api.v2.web.create_events", project_id="0"
        ).removesuffix("0/events"),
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
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(PastTheGuards)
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
    # /api/v1 keeps the plain-text refusals of the two guards above.
    app.add_middleware(PlainGuardRefusals)

    # The canonical exception handler renders its error page/partial through this instance.
    app.state.templates = error_templates
    # Every error answer: the one error model on /api/v2, the released bodies on /api/v1 (the module's
    # frozen_error region), an HTML partial or page on the web routes.
    # On the app and on every sub-app mounted on it (after the mounts above).
    install_error_handlers(app, headers=apply_security_headers)
    # Per-route limits (slowapi) find their limiter on app.state.
    app.state.limiter = limiter

    _publish_ingest_schemas(app)

    return app


app = create_application()
