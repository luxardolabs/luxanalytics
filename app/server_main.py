"""The image's start, `python -m app.server_main` (repo.logging_canonical, the entrypoint module).

The app module is imported once, as `app.main`, and uvicorn's import string finds that same module:
one application is built and instrumented. One process, and the app's own logging for uvicorn too
(`log_config=None`): uvicorn's CLI would read its settings, worker count included, from the
deploy's env file.

A stop fits the container's 10 s grace (`docker stop`): in-flight requests get REQUEST_DRAIN_SECONDS,
then the lifespan closes the database within ENGINE_DISPOSE_TIMEOUT_SECONDS, Redis within
REPLAY_CLOSE_DRAIN_SECONDS, and flushes traces within TRACE_FLUSH_TIMEOUT_MILLIS (9 s in all). A request stuck on a database that stopped answering is cut off at
the drain bound instead of holding the stop until the container is killed.
"""

import sys
from types import FrameType

import uvicorn

from app.core.config import settings
from app.core.logging_config import configure_logging
from app.core.telemetry import current_trace_ids

REQUEST_DRAIN_SECONDS = 2
STARTUP_FAILURE = 3  # uvicorn's exit code for a startup that failed


class _Server(uvicorn.Server):
    """uvicorn reads a stop only once startup has returned, and startup waits up to two minutes for
    the database. Nothing is served or held before then, so a stop ends the start at once."""

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if not self.started:
            raise SystemExit(128 + sig)
        super().handle_exit(sig, frame)


def main() -> None:
    # Logging first (repo.logging_canonical), with the fields app.main's import-time call uses.
    configure_logging(
        service="luxanalytics",
        version=settings.APP_VERSION,
        environment=settings.ENVIRONMENT,
        trace_ids=current_trace_ids,
    )
    server = _Server(
        uvicorn.Config(
            "app.main:app",
            host="0.0.0.0",
            port=4000,
            workers=1,
            log_config=None,
            # The proxy's access log is the record of requests; uvicorn's would log every query string.
            access_log=False,
            timeout_graceful_shutdown=REQUEST_DRAIN_SECONDS,
            # The app opens no WebSocket. With a library for them, uvicorn hands the app a handshake no
            # request limit counts, and logs its whole path and query.
            ws="none",
            # app.core.client_ip reads X-Forwarded-For against TRUSTED_PROXIES. uvicorn's own reading,
            # switched by FORWARDED_ALLOW_IPS in the env file, would replace the peer before it.
            proxy_headers=False,
        )
    )
    server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
