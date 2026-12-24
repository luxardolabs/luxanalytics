"""The image's start (`python -m app.server_main`): one process serving the application `app.main` builds, built
once, with uvicorn's own logging config off."""

import subprocess
import sys

# Counts every FastAPI application constructed, then either imports app.main or runs the start the
# way `python -m app.server_main` does, with the server resolving its target instead of serving it.
_PROBE = """
import runpy, sys
import fastapi
import uvicorn
from uvicorn.importer import import_from_string

built = []
original = fastapi.FastAPI.__init__
def counting(self, *args, **kwargs):
    built.append(1)
    original(self, *args, **kwargs)
fastapi.FastAPI.__init__ = counting

served = []
def run(self):
    self.started = True
    served.append((import_from_string(self.config.app), self.config))
uvicorn.Server.run = run

if sys.argv[1] == "import":
    import app.main
else:
    runpy.run_module("app.server_main", run_name="__main__", alter_sys=True)
    target, config = served[0]
    assert target is sys.modules["app.main"].app, "the served app is not app.main's"
    assert config.workers == 1 and config.log_config is None
    assert config.timeout_graceful_shutdown == 2
    assert not config.access_log
print(len(built))
"""


def _apps_built(mode: str) -> int:
    done = subprocess.run(
        [sys.executable, "-c", _PROBE, mode],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return int(done.stdout.strip().splitlines()[-1])


def test_a_stop_fits_the_containers_grace() -> None:
    """Request drain, database close, Redis close (its replay-mark drain) and trace flush, each
    bounded, add up to less than the 10 s `docker stop` waits before it kills the process."""
    import app.main as main_module
    import app.server_main as entry
    from app.core.redis_client import REPLAY_CLOSE_DRAIN_SECONDS

    budget = (
        entry.REQUEST_DRAIN_SECONDS
        + main_module.ENGINE_DISPOSE_TIMEOUT_SECONDS
        + REPLAY_CLOSE_DRAIN_SECONDS
        + main_module.TRACE_FLUSH_TIMEOUT_MILLIS / 1000
    )

    assert budget < 10


def test_the_start_builds_the_application_once() -> None:
    imported = _apps_built("import")

    assert imported >= 1
    assert _apps_built("start") == imported
