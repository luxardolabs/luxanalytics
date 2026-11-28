"""The image's start, `python -m app` (repo.logging_canonical, the entrypoint module).

The app module is imported once, as `app.main`, and uvicorn's import string finds that same module:
one application is built and instrumented. One process, and the app's own logging for uvicorn too
(`log_config=None`): uvicorn's CLI would read its settings, worker count included, from the
deploy's env file.
"""

import uvicorn

from app.main import configure_app_logging


def main() -> None:
    configure_app_logging()
    uvicorn.run("app.main:app", host="0.0.0.0", port=4000, workers=1, log_config=None)


if __name__ == "__main__":
    main()
