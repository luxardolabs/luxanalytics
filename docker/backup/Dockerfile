# The luxanalytics_backup service's image: postgres's pg_dump and the backup loop (scripts/backup.sh,
# LUXANALYTI-14), baked in. The prod-deploy block sends the node compose.yml and its env file only, and
# refuses a service that bind-mounts a file the repo tracks, so the script ships in an image the image
# block publishes (IMAGES: `backup`), released with the app at the same :VERSION.
FROM postgres:16-alpine AS production

# Current OS packages (the release gate refuses fixable HIGH/CRITICAL). The image block passes today's
# UTC date, so the build cache re-runs this layer daily (repo.os_packages_refreshed).
ARG OS_UPGRADE_DATE
RUN apk upgrade --no-cache

COPY --chmod=0555 scripts/backup.sh /usr/local/bin/backup.sh

# Provenance (luxarch --doc FLEET-BUILD-DEPLOY-STANDARD, "Image labels").
ARG BUILD_VERSION= BUILD_COMMIT= BUILD_TIMESTAMP=
LABEL org.opencontainers.image.version="$BUILD_VERSION" \
      org.opencontainers.image.revision="$BUILD_COMMIT" \
      org.opencontainers.image.created="$BUILD_TIMESTAMP" \
      org.opencontainers.image.source="https://github.com/luxardolabs/luxanalytics" \
      org.opencontainers.image.title="luxanalytics-backup"

ENTRYPOINT ["/usr/local/bin/backup.sh"]
