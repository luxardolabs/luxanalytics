"""How long each app's events are kept, and the daily totals that outlive them (docs/adrs/001).

`apps.retention_days` is empty for every app stored before this: the server's EVENT_RETENTION_DAYS
applies, and with that unset too every event is kept. `daily_totals` starts empty; a day is written to it
in the transaction that deletes the day's events.

Adding a nullable column rewrites no table. The ALTER needs an exclusive lock on `apps`, so its wait is
bounded: past LOCK_TIMEOUT the migration fails, changes nothing, and is safe to run again.

Downgrade drops both, and with `daily_totals` the only record of the days already deleted.

Revision ID: 015_retention
Revises: 014_app_kind_and_hosts
Create Date: 2026-12-26 21:00:00.000000
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "015_retention"
down_revision = "014_app_kind_and_hosts"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.add_column("apps", sa.Column("retention_days", sa.Integer(), nullable=True))
    op.create_table(
        "daily_totals",
        sa.Column("app_id", sa.String(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("events", sa.BigInteger(), nullable=False),
        sa.Column("visitors", sa.BigInteger(), nullable=False),
        sa.Column("visits", sa.BigInteger(), nullable=False),
        sa.Column("screens", postgresql.JSONB(), nullable=False),
        sa.Column("stored_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("app_id", "day", name="pk_daily_totals"),
    )


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.drop_table("daily_totals")
    op.drop_column("apps", "retention_days")
