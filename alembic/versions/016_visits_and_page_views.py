"""A website's visits and page views, one row each, beside its events (docs/adrs/005).

Two new empty tables; no stored row is read or changed. Ingest fills them from here on. No released version
holds a website, so there is nothing to fill them with; a server that ran an unreleased build with one
runs `python -m app.scripts.rebuild_visits` after this.

Downgrade drops both. After upgrading again, run the same script: events stored in between have no rows.

Revision ID: 016_visits_and_page_views
Revises: 015_retention
Create Date: 2026-12-26 23:00:00.000000
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "016_visits_and_page_views"
down_revision = "015_retention"
branch_labels = None
depends_on = None


def _moment(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False)


def _event(name: str) -> sa.Column[object]:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=False)


def upgrade() -> None:
    op.create_table(
        "page_views",
        sa.Column("app_id", sa.String(), nullable=False),
        sa.Column("view_key", sa.String(length=36), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=True),
        sa.Column("visitor_id", sa.String(), nullable=True),
        sa.Column("visitor_kept", sa.Boolean(), nullable=False),
        sa.Column("views", sa.Integer(), nullable=False),
        _moment("viewed_at"),
        _event("first_event_id"),
        _moment("received_at"),
        sa.Column("status", sa.Integer(), nullable=True),
        *(
            sa.Column(name, sa.Float(), nullable=True)
            for name in (
                "visible_ms",
                "scroll_pct",
                "load_ms",
                "ttfb_ms",
                "fcp_ms",
                "lcp_ms",
                "inp_ms",
                "cls",
            )
        ),
        sa.PrimaryKeyConstraint("app_id", "view_key", name="pk_page_views"),
    )
    op.create_index(
        "ix_page_views_app_id_received_at", "page_views", ["app_id", "received_at"]
    )
    op.create_index(
        "ix_page_views_app_id_session_id", "page_views", ["app_id", "session_id"]
    )
    op.create_index("ix_page_views_visitor_id", "page_views", ["visitor_id"])
    op.create_table(
        "visits",
        sa.Column("app_id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("visitor_id", sa.String(), nullable=False),
        _moment("started_at"),
        _event("first_event_id"),
        _moment("ended_at"),
        _event("last_event_id"),
        _moment("received_at"),
        sa.Column("page_views", sa.Integer(), nullable=False),
        sa.Column("actions", sa.Integer(), nullable=False),
        sa.Column("visible_ms", sa.Float(), nullable=True),
        *(
            sa.Column(name, sa.String(), nullable=True)
            for name in (
                "entry",
                "exit",
                "host",
                "referrer_host",
                "utm_source",
                "utm_medium",
                "utm_campaign",
                "utm_term",
                "utm_content",
                "country",
                "region",
                "city",
                "browser",
                "os",
                "device_type",
            )
        ),
        sa.PrimaryKeyConstraint("app_id", "session_id", name="pk_visits"),
    )
    op.create_index("ix_visits_app_id_received_at", "visits", ["app_id", "received_at"])
    op.create_index("ix_visits_visitor_id", "visits", ["visitor_id"])


def downgrade() -> None:
    op.drop_table("visits")
    op.drop_table("page_views")
