"""An app is a mobile app or a website, and a website names the hosts its pages are served from.

`kind` is what an app sends (the DSN and HMAC ingest, or the web beacon) and `allowed_hosts` the
hosts whose pages may post a website's events. Every app stored before this is a mobile app. Both
defaults are needed only to fill the existing rows, so the server defaults go in the same migration.

Adding a column with a constant default rewrites no table. The ALTER needs an exclusive lock on
`apps`, so its wait is bounded: past LOCK_TIMEOUT the migration fails, changes nothing, and is safe
to run again.

Downgrade drops both columns; a website is then an app like any other.

Revision ID: 014_app_kind_and_hosts
Revises: 013_apps_live_unique_keys
Create Date: 2026-12-26 18:00:00.000000
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "014_app_kind_and_hosts"
down_revision = "013_apps_live_unique_keys"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column(
        "apps",
        sa.Column("kind", sa.String(20), nullable=False, server_default="mobile"),
    )
    op.add_column(
        "apps",
        sa.Column(
            "allowed_hosts",
            postgresql.ARRAY(sa.String(253)),
            nullable=False,
            server_default="{}",
        ),
    )
    op.alter_column("apps", "kind", server_default=None)
    op.alter_column("apps", "allowed_hosts", server_default=None)


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_column("apps", "allowed_hosts")
    op.drop_column("apps", "kind")
