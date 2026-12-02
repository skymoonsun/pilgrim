"""Crawl configuration schemas (create / update / response)."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import ScraperProfile


def _validate_raw_body_spec(spec: dict | None) -> dict | None:
    """Reject malformed ``raw_body`` extraction specs.

    ``raw_body`` is a whole-response mode, so it cannot be combined with
    ``fields``, and ``max_bytes`` must be a positive integer.
    """
    if not spec or "raw_body" not in spec:
        return spec
    if "fields" in spec:
        raise ValueError("extraction_spec cannot combine 'raw_body' with 'fields'")
    raw_body = spec["raw_body"]
    max_bytes = raw_body.get("max_bytes") if isinstance(raw_body, dict) else None
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("raw_body.max_bytes must be a positive integer")
    return spec


# ── Create ───────────────────────────────────────────────────────
class CrawlConfigCreate(BaseModel):
    """Payload for creating a new crawl configuration."""

    name: str = Field(
        ..., min_length=1, max_length=100, description="Unique config name"
    )
    description: str | None = Field(
        default=None, max_length=2000, description="Human-readable description"
    )
    scraper_profile: ScraperProfile = Field(
        default=ScraperProfile.FETCHER,
        description="Scrapling fetcher profile",
    )
    fetch_options: dict | None = Field(
        default=None,
        description="JSONB: timeouts, impersonate, stealthy_headers, etc.",
    )
    extraction_spec: dict = Field(
        default_factory=dict,
        description="JSONB: CSS/XPath selectors, field mappings",
    )
    spider_entrypoint: str | None = Field(
        default=None,
        max_length=255,
        description="Optional spider module path",
    )
    use_proxy: bool = False
    rotate_user_agent: bool = True
    custom_headers: dict | None = None
    custom_delay: Decimal | None = Field(
        default=None, ge=0, description="Seconds between requests"
    )
    max_concurrent: int | None = Field(
        default=None, ge=1, description="Max concurrent requests"
    )
    is_active: bool = True

    @field_validator("extraction_spec")
    @classmethod
    def _check_extraction_spec(cls, value: dict) -> dict:
        return _validate_raw_body_spec(value) or {}


# ── Update (partial) ────────────────────────────────────────────
class CrawlConfigUpdate(BaseModel):
    """Payload for partially updating a crawl configuration."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    scraper_profile: ScraperProfile | None = None
    fetch_options: dict | None = None
    extraction_spec: dict | None = None
    spider_entrypoint: str | None = None
    use_proxy: bool | None = None
    rotate_user_agent: bool | None = None
    custom_headers: dict | None = None
    custom_delay: Decimal | None = None
    max_concurrent: int | None = None
    is_active: bool | None = None

    @field_validator("extraction_spec")
    @classmethod
    def _check_extraction_spec(cls, value: dict | None) -> dict | None:
        return _validate_raw_body_spec(value)


# ── Response ─────────────────────────────────────────────────────
class CrawlConfigResponse(BaseModel):
    """Single crawl configuration response."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str | None
    scraper_profile: ScraperProfile
    fetch_options: dict | None
    extraction_spec: dict
    spider_entrypoint: str | None
    use_proxy: bool
    rotate_user_agent: bool
    custom_headers: dict | None
    custom_delay: Decimal | None
    max_concurrent: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


# ── List response ────────────────────────────────────────────────
class CrawlConfigListResponse(BaseModel):
    """Paginated list of crawl configurations."""

    items: list[CrawlConfigResponse]
    total: int
