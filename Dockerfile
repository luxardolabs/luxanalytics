# luxarch:css-stage asset v2 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit css-stage`.
# ---- css: compile the stylesheet; only its output reaches the app image (luxarch --doc FLEET-BUILD-DEPLOY-STANDARD) ----
# Paste above your app stage, then copy ONLY the output into it:
#   COPY --from=css /build/app/static/css/app.css /app/app/static/css/app.css
# Node, node_modules and the Tailwind toolchain never reach the runtime image.
# APP_DIR is the app's directory WITHIN the build context; unset, it is the context itself. When the
# image builds from a wider context than the app (`-f apps/backend/Dockerfile` from the repo root, to
# vendor a shared package), bind it ONCE above the Dockerfile's first FROM, outside this block:
#   ARG APP_DIR=apps/backend
# The COPY --from line above is unchanged: the stage lays the app directory out at /build either way.
FROM node:24-slim AS css
ARG APP_DIR
WORKDIR /build
COPY ${APP_DIR:-.}/package.json ${APP_DIR:-.}/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ${APP_DIR:-.}/ .
RUN npm run build:css
# ---- end css stage ----

# ---- builder: resolve the lock into a venv; the build tooling never reaches the runtime ----
FROM python:3.14-slim AS builder

# Matches the Poetry that writes poetry.lock (2.x reads the [project] table).
ENV POETRY_VERSION=2.4.1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN pip install --no-cache-dir poetry==${POETRY_VERSION} \
    && python -m venv /opt/venv

WORKDIR /build
COPY pyproject.toml poetry.lock VERSION ./
# Into the active venv (VIRTUAL_ENV), main group only; then pip leaves the venv: it vendors
# urllib3/msgpack/setuptools that no lock upgrade reaches, and the app never runs pip.
RUN poetry install --no-root --only main \
    && /opt/venv/bin/python -m pip uninstall -y pip

# ---- production: what ships (the default — last — stage) ----
FROM python:3.14-slim AS production

# Current OS packages (the release gate refuses fixable HIGH/CRITICAL), and no pip in the system
# interpreter either. The image block passes today's UTC date, so the build cache re-runs this layer
# daily (repo.os_packages_refreshed); the healthcheck needs no curl (scripts/healthcheck.py).
ARG OS_UPGRADE_DATE
RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip

ENV VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY VERSION ./
COPY app ./app
# The stylesheet the css stage compiled (gitignored in the repo; built here, every image).
COPY --from=css /build/app/static/css/app.css /app/app/static/css/app.css
COPY alembic ./alembic
COPY alembic.ini ./
# The container's one healthcheck probe (luxarch --emit healthcheck): standard library only.
COPY scripts/healthcheck.py ./scripts/healthcheck.py

# The code stays root-owned: the runtime user reads it and can rewrite none of it. COPY keeps each
# file's mode from the build context, so a 0600 file in a checkout would be unreadable and a 0666 one
# writable: set both. The app writes nothing to disk (logs go to stdout), so it owns no directory here.
RUN chmod -R a+rX,go-w /app && useradd -m -u 1000 luxanalytics
# Bytecode for the standard library, the installed packages and the app
# (repo.python_bytecode_compiled): the base image ships none, Poetry installs without compiling and
# the runtime user cannot write __pycache__, so every process would recompile its imports. A package file that does not compile is skipped, as pip does; the app's must compile.
RUN python -m compileall -q -j 0 $(python -c 'import sysconfig; p = sysconfig.get_paths(); print(p["stdlib"], p["purelib"])') || true; python -m compileall -q -j 0 /app
USER luxanalytics

# Readiness: 2xx only while the database answers (fw.compose_app_healthcheck_ready).
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python", "-I", "-S", "/app/scripts/healthcheck.py", "http", "/health/ready", "4000"]

EXPOSE 4000

# Provenance: the canonical build-arg names feed the portable OCI labels
# (luxarch --doc FLEET-BUILD-DEPLOY-STANDARD, "Image labels"). .created is RFC-3339 UTC.
ARG BUILD_VERSION= BUILD_COMMIT= BUILD_TIMESTAMP=
ENV BUILD_TIMESTAMP=${BUILD_TIMESTAMP}
ENV BUILD_COMMIT=${BUILD_COMMIT}

LABEL org.opencontainers.image.version="$BUILD_VERSION" \
      org.opencontainers.image.revision="$BUILD_COMMIT" \
      org.opencontainers.image.created="$BUILD_TIMESTAMP" \
      org.opencontainers.image.source="https://github.com/luxardolabs/luxanalytics" \
      org.opencontainers.image.title="luxanalytics"

# The entrypoint module: configure_logging(), then uvicorn.run in one process (app/server_main.py).
CMD ["python", "-m", "app.server_main"]

# ---- test: the SHIPPED layers + the dev group, from the same lock ----
# FROM production, putting back what production stripped (FLEET-BUILD-DEPLOY-STANDARD, "Lint &
# test images"). Built LOCALLY by `make test` (tagged per checkout, never pushed); source is
# over-mounted at run time. Root, so the over-mounted checkout's ownership doesn't matter.
FROM production AS test
USER root
ENV POETRY_VIRTUALENVS_CREATE=false POETRY_NO_INTERACTION=1
COPY pyproject.toml poetry.lock ./
RUN python -m ensurepip \
    && python -m pip install --no-cache-dir poetry==2.4.1 \
    && poetry install --no-root --with dev

# The default target stays the shipped image.
FROM production
