"""Store catalog crawls: sources, runs, the page queue and the offers read.

- ``catalog_sources`` — one row per store profile
  (:data:`app.crawlers.catalog.profiles.PROFILES`); operational settings
  (active, interval) live here, parsing rules in code.
- ``catalog_runs``    — one full pass over a store's catalogue.
- ``catalog_pages``   — the URLs to fetch; ``listed_run_id`` puts a page
  in a run's queue, ``last_attempt_at`` past the run's start takes it out.
- ``catalog_items``   — the offers read from the pages (one page can hold
  several); the feed file is built from these.
"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SQLEnum,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin
from app.models.enums import CatalogRunStatus


class CatalogSource(Base, UUIDMixin, TimestampMixin):
    """A store whose catalogue pilgrim crawls for prices."""

    __tablename__ = "catalog_sources"

    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: A new run starts this long after the previous one started.
    interval_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    #: Seconds between two requests to the store.
    delay_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    #: Items not read again for this long drop out of the feed.
    item_ttl_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=72)
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_feed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_feed_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_feed_items: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def __repr__(self) -> str:
        return f"<CatalogSource(slug={self.slug!r}, active={self.active})>"


class CatalogRun(Base, UUIDMixin, TimestampMixin):
    """One pass over a store's catalogue."""

    __tablename__ = "catalog_runs"

    source_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("catalog_sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[CatalogRunStatus] = mapped_column(
        SQLEnum(CatalogRunStatus, name="catalog_run_status_enum"),
        nullable=False,
        default=CatalogRunStatus.DISCOVERING,
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Requests wait until then (set after repeated blocks / errors).
    paused_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pages_listed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages_blocked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Blocked answers in a row (resets on a good page).
    blocked_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: How often the run paused for blocks.
    block_pauses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Skip reasons → count, errors → count (for the admin view).
    stats: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class CatalogPage(Base, UUIDMixin, TimestampMixin):
    """A product (or listing) URL of a store."""

    __tablename__ = "catalog_pages"
    __table_args__ = (
        UniqueConstraint("source_id", "url", name="uq_catalog_pages_source_url"),
        Index("ix_catalog_pages_queue", "source_id", "listed_run_id", "last_attempt_at"),
    )

    source_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("catalog_sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    listed_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_ok_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class CatalogItem(Base, UUIDMixin, TimestampMixin):
    """One offer read from a store page (or a Shopify catalogue entry)."""

    __tablename__ = "catalog_items"
    __table_args__ = (
        UniqueConstraint("source_id", "key", name="uq_catalog_items_source_key"),
        Index("ix_catalog_items_feed", "source_id", "skip", "gone", "last_seen_at"),
    )

    source_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("catalog_sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    page_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("catalog_pages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    #: Stable identity within the store (the offer URL).
    key: Mapped[str] = mapped_column(String(1000), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    original_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    in_stock: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    image: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    drm: Mapped[str | None] = mapped_column(String(32), nullable=True)
    region: Mapped[str | None] = mapped_column(String(16), nullable=True)
    product_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    offer_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    app_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gtin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Why the item is not in the feed (``None`` = listed).
    skip: Mapped[str | None] = mapped_column(String(200), nullable=True)
    gone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
