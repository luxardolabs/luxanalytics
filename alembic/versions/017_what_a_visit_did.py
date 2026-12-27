"""What was done in a website's visit, on its row (docs/adrs/005).

A new column, empty on every row; no stored value is read or changed. Ingest fills it from here on. A
server that already holds visits runs `python -m app.scripts.rebuild_visits` after this.

Downgrade drops it. After upgrading again, run the same script.

Revision ID: 017_what_a_visit_did
Revises: 016_visits_and_page_views
Create Date: 2026-12-27 14:00:00.000000
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "017_what_a_visit_did"
down_revision = "016_visits_and_page_views"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "visits",
        sa.Column(
            "did", postgresql.ARRAY(sa.String()), server_default="{}", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("visits", "did")
