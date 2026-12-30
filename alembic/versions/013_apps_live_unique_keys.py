"""Apps' keys are unique over live rows; the deleted_at index goes (the emitted soft-delete asset).

The App model is on the emitted SoftDeleteMixin (fw.soft_delete_mixin), whose `deleted_at` carries no
index, and its natural keys are live_unique (fw.soft_delete_partial_unique): a unique index WHERE
deleted_at IS NULL. A deleted app still keeps its app_id for good: AppCoreService.create_app refuses
any id a row holds, deleted or not (owner ruling, LUXANALYTI-104).

Expand-contract: each new partial index is built before the full one it replaces is dropped, so a key
is enforced throughout and the running release serves as before. Checked first: no two live rows
share a key (a duplicate fails the CREATE and the migration changes nothing). The apps table holds a
handful of rows, so the brief locks are bounded at LOCK_TIMEOUT; past it the migration fails, changes
nothing, and is safe to run again.

Downgrade puts the full unique indexes and the deleted_at index back; it fails if a deleted and a live
row then share a key (only possible after this revision), which nothing creates (create_app refuses).

Revision ID: 013_apps_live_unique_keys
Revises: 012_drop_chain_only_defaults
Create Date: 2026-11-30 22:30:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "013_apps_live_unique_keys"
down_revision = "012_drop_chain_only_defaults"
branch_labels = None
depends_on = None

LOCK_TIMEOUT = "5s"
LIVE_ROWS = "deleted_at IS NULL"
KEYS = ("public_id", "project_id", "app_id")


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for column in KEYS:
        op.create_index(
            f"uq_apps_{column}",
            "apps",
            [column],
            unique=True,
            postgresql_where=sa.text(LIVE_ROWS),
        )
        op.drop_index(f"ix_apps_{column}", table_name="apps")
    op.drop_index("ix_apps_deleted_at", table_name="apps")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    op.create_index("ix_apps_deleted_at", "apps", ["deleted_at"])
    for column in KEYS:
        op.create_index(f"ix_apps_{column}", "apps", [column], unique=True)
        op.drop_index(f"uq_apps_{column}", table_name="apps")
