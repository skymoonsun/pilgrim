"""Crawl configuration schemas (create / update / response)."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import ScraperProfile


def _validate_children(name: str, field: dict) -> None:
    """Reject a malformed ``children`` (repeated rows) field."""
    selector = field.get("selector")
    if not isinstance(selector, str) or not selector.strip():
        raise ValueError(f"{name}: a field with 'children' needs a selector")
    if field.get("type", "css") not in {"css", "xpath"}:
        raise ValueError(f"{name}: a field with 'children' must use css or xpath")
    children = field["children"]
    if not isinstance(children, dict) or not children:
        raise ValueError(f"{name}.children must define at least one field")
    for child_name, child in children.items():
        if not isinstance(child, dict) or child.get("type", "css") not in {"css", "xpath"}:
            raise ValueError(f"{name}.children.{child_name} must use css or xpath")
        if "children" in child:
            raise ValueError(f"{name}.children.{child_name} cannot be nested further")
    limit = field.get("limit", 1)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"{name}.limit must be a positive integer")


def _validate_extraction_spec(spec: dict | None) -> dict | None:
    """Reject malformed ``children`` fields and ``raw_body`` specs.

    ``raw_body`` is a whole-response mode, so it cannot be combined with
    ``fields``, and ``max_bytes`` must be a positive integer.
    """
    if not spec:
        return spec
    fields = spec.get("fields")
    if isinstance(fields, dict):
        for name, field in fields.items():
            if isinstance(field, dict) and "children" in field:
                _validate_children(name, field)
    if "raw_body" not in spec:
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
        return _validate_extraction_spec(value) or {}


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
        return _validate_extraction_spec(value)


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
