"""Schemas for store catalog crawl endpoints (``/api/v1/catalog``)."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import CatalogRunStatus


class CatalogRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: CatalogRunStatus
    started_at: datetime
    finished_at: datetime | None = None
    paused_until: datetime | None = None
    pages_listed: int
    pages_done: int
    pages_failed: int
    pages_blocked: int
    items_ok: int
    items_skipped: int
    block_pauses: int
    stats: dict[str, Any] | None = None
    error: str | None = None


class CatalogSourceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    name: str
    active: bool
    interval_hours: int
    delay_seconds: float
    item_ttl_hours: int
    next_run_at: datetime | None = None
    last_feed_at: datetime | None = None
    last_feed_path: str | None = None
    last_feed_items: int | None = None


class CatalogSourceSummary(BaseModel):
    source: CatalogSourceResponse
    last_run: CatalogRunResponse | None = None
    items_listed: int = 0


class CatalogSourceUpdate(BaseModel):
    active: bool | None = None
    interval_hours: int | None = Field(None, ge=1, le=24 * 14)
    delay_seconds: float | None = Field(None, ge=0.5, le=60)
    item_ttl_hours: int | None = Field(None, ge=6, le=24 * 30)


class CatalogItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    url: str
    title: str | None = None
    name: str | None = None
    external_id: str | None = None
    price: Decimal | None = None
    original_price: Decimal | None = None
    currency: str | None = None
    in_stock: bool | None = None
    drm: str | None = None
    region: str | None = None
    product_type: str | None = None
    offer_type: str | None = None
    app_id: str | None = None
    skip: str | None = None
    gone: bool
    last_seen_at: datetime


class CatalogItemListResponse(BaseModel):
    items: list[CatalogItemResponse]
    total: int


class CatalogFeedResponse(BaseModel):
    path: str | None
    items: int
