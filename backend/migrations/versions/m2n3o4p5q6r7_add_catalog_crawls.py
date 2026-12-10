"""add store catalog crawl tables

``catalog_sources`` / ``catalog_runs`` / ``catalog_pages`` /
``catalog_items`` back ``pilgrim.catalog.tick`` (store price crawls that
write a price feed file per store).  The run status enum stores member
*names* (``DISCOVERING`` ...), like every ``sa.Enum(<PyEnum>)`` column here.

Revision ID: m2n3o4p5q6r7
Revises: l1m2n3o4p5q6
Create Date: 2026-12-11 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "m2n3o4p5q6r7"
down_revision: str | None = "l1m2n3o4p5q6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS = postgresql.ENUM(
    "DISCOVERING",
    "CRAWLING",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    name="catalog_run_status_enum",
    create_type=False,
)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    _STATUS.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "catalog_sources",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("interval_hours", sa.Integer(), server_default="24", nullable=False),
        sa.Column("delay_seconds", sa.Float(), server_default="1.0", nullable=False),
        sa.Column("item_ttl_hours", sa.Integer(), server_default="72", nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_feed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_feed_path", sa.String(length=500), nullable=True),
        sa.Column("last_feed_items", sa.Integer(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_index("ix_catalog_sources_created_at", "catalog_sources", ["created_at"])
    op.create_index("ix_catalog_sources_updated_at", "catalog_sources", ["updated_at"])

    op.create_table(
        "catalog_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=False),
        sa.Column("status", _STATUS, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pages_listed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pages_done", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pages_failed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pages_blocked", sa.Integer(), server_default="0", nullable=False),
        sa.Column("items_ok", sa.Integer(), server_default="0", nullable=False),
        sa.Column("items_skipped", sa.Integer(), server_default="0", nullable=False),
        sa.Column("blocked_streak", sa.Integer(), server_default="0", nullable=False),
        sa.Column("block_pauses", sa.Integer(), server_default="0", nullable=False),
        sa.Column("stats", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(["source_id"], ["catalog_sources.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_catalog_runs_source_id", "catalog_runs", ["source_id"])
    op.create_index("ix_catalog_runs_status", "catalog_runs", ["status"])
    op.create_index("ix_catalog_runs_created_at", "catalog_runs", ["created_at"])
    op.create_index("ix_catalog_runs_updated_at", "catalog_runs", ["updated_at"])

    op.create_table(
        "catalog_pages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=False),
        sa.Column("url", sa.String(length=1000), nullable=False),
        sa.Column("listed_run_id", sa.UUID(), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("error_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("gone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["source_id"], ["catalog_sources.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", "url", name="uq_catalog_pages_source_url"),
    )
    op.create_index(
        "ix_catalog_pages_queue",
        "catalog_pages",
        ["source_id", "listed_run_id", "last_attempt_at"],
    )
    op.create_index("ix_catalog_pages_created_at", "catalog_pages", ["created_at"])
    op.create_index("ix_catalog_pages_updated_at", "catalog_pages", ["updated_at"])

    op.create_table(
        "catalog_items",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("source_id", sa.UUID(), nullable=False),
        sa.Column("page_id", sa.UUID(), nullable=True),
        sa.Column("key", sa.String(length=1000), nullable=False),
        sa.Column("url", sa.String(length=1000), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=True),
        sa.Column("name", sa.String(length=500), nullable=True),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        sa.Column("price", sa.Numeric(12, 2), nullable=True),
        sa.Column("original_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("in_stock", sa.Boolean(), nullable=True),
        sa.Column("image", sa.String(length=1000), nullable=True),
        sa.Column("drm", sa.String(length=32), nullable=True),
        sa.Column("region", sa.String(length=16), nullable=True),
        sa.Column("product_type", sa.String(length=32), nullable=True),
        sa.Column("offer_type", sa.String(length=16), nullable=True),
        sa.Column("app_id", sa.String(length=32), nullable=True),
        sa.Column("gtin", sa.String(length=32), nullable=True),
        sa.Column("skip", sa.String(length=200), nullable=True),
        sa.Column("gone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("price_changed_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(["source_id"], ["catalog_sources.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["page_id"], ["catalog_pages.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_id", "key", name="uq_catalog_items_source_key"),
    )
    op.create_index("ix_catalog_items_page_id", "catalog_items", ["page_id"])
    op.create_index(
        "ix_catalog_items_feed",
        "catalog_items",
        ["source_id", "skip", "gone", "last_seen_at"],
    )
    op.create_index("ix_catalog_items_created_at", "catalog_items", ["created_at"])
    op.create_index("ix_catalog_items_updated_at", "catalog_items", ["updated_at"])


def downgrade() -> None:
    op.drop_table("catalog_items")
    op.drop_table("catalog_pages")
    op.drop_table("catalog_runs")
    op.drop_table("catalog_sources")
    _STATUS.drop(op.get_bind(), checkfirst=True)
