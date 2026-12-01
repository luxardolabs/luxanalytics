# The luxanalytics_backup service's image: the PostgreSQL 16 client (pg_dump, matching the server) and
# the backup loop (scripts/backup.sh, daily dumps), baked in. The prod-deploy block sends the node
# compose.yml and its env file only, and refuses a service that bind-mounts a file the repo tracks, so
# the script ships in an image the image block publishes (IMAGES: `backup`), released with the app at
# the same :VERSION. Alpine and the client package alone: the loop needs pg_dump and BusyBox's date,
# find, mv, rm and sleep, and nothing of a server image (its entrypoint, gosu, the server binaries).
FROM alpine:3.22 AS production

# Current OS packages (the release gate refuses fixable HIGH/CRITICAL). The image block passes today's
# UTC date, so the build cache re-runs this layer daily (repo.os_packages_refreshed).
ARG OS_UPGRADE_DATE
RUN apk upgrade --no-cache \
    && apk add --no-cache postgresql16-client

COPY --chmod=0555 scripts/backup.sh /usr/local/bin/backup.sh

# Provenance (luxarch --doc FLEET-BUILD-DEPLOY-STANDARD, "Image labels").
ARG BUILD_VERSION= BUILD_COMMIT= BUILD_TIMESTAMP=
LABEL org.opencontainers.image.version="$BUILD_VERSION" \
      org.opencontainers.image.revision="$BUILD_COMMIT" \
      org.opencontainers.image.created="$BUILD_TIMESTAMP" \
      org.opencontainers.image.source="https://github.com/luxardolabs/luxanalytics" \
      org.opencontainers.image.title="luxanalytics-backup"

ENTRYPOINT ["/usr/local/bin/backup.sh"]
